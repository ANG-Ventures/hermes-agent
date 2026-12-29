"""Shared gateway restart constants and supervisor detection helpers."""

import importlib
import math
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping

from hermes_cli.config import DEFAULT_CONFIG
# v0.23.6 processes cache hermes_constants at boot before GATEWAY_FATAL_CONFIG_EXIT_CODE moved there.
GATEWAY_FATAL_CONFIG_EXIT_CODE = getattr(
    importlib.import_module("hermes_constants"), "GATEWAY_FATAL_CONFIG_EXIT_CODE", 78
)

# EX_TEMPFAIL (sysexits.h): ask the service manager to restart after a graceful drain/reload.
GATEWAY_SERVICE_RESTART_EXIT_CODE = 75
# EX_CONFIG (sysexits.h): fatal configuration error (token collision, no platforms);
# the s6 finish script maps it to exit 125 so the supervisor stops restarting.
# See #51228. GATEWAY_FATAL_CONFIG_EXIT_CODE (78) lives in hermes_constants, imported above,
# so a launch whose dependencies cannot load yet can park its supervisor with it too.


def map_fatal_config_exit_for_launchd(returncode: int) -> int:
    """Translate gateway EX_CONFIG so launchd can park the job.

    systemd uses ``RestartPreventExitStatus=78``; s6 maps 78→125. launchd cannot
    gate on a specific status, and unconditional ``KeepAlive=true`` respawns 78
    forever (#89477). The generated plist uses ``KeepAlive.SuccessfulExit=false``;
    mapping 78→0 is a deliberate stop. Exit 75 (please restart) and other
    failures pass through so KeepAlive still relaunches them. Negative ``wait()``
    codes (signals) are left to the caller.
    """
    if returncode == GATEWAY_FATAL_CONFIG_EXIT_CODE:
        return 0
    return returncode

# Set by ``hermes gateway run --external-supervisor``. Unlike systemd's INVOCATION_ID
# and launchd's XPC_SERVICE_NAME, this survives wrappers that replace the child
# environment (e.g. ``sudo env -i``).
EXTERNAL_GATEWAY_SUPERVISOR_ENV = "HERMES_GATEWAY_EXTERNAL_SUPERVISOR"

# Forwarded by the stderr-timestamp launchd wrapper (hermes_cli/stderr_timestamp.py) to the gateway
# grandchild, which sees ``XPC_SERVICE_NAME=0``. Read only via :func:`launchd_job_label`.
LAUNCHD_LABEL_ENV = "HERMES_LAUNCHD_LABEL"

DEFAULT_GATEWAY_RESTART_DRAIN_TIMEOUT = float(DEFAULT_CONFIG["agent"]["restart_drain_timeout"])
DEFAULT_GATEWAY_SIGNAL_INTERRUPT_GRACE_TIMEOUT = float(DEFAULT_CONFIG["gateway"]["signal_interrupt_grace_timeout"])
DEFAULT_GATEWAY_POST_INTERRUPT_GRACE_TIMEOUT = 5.0

# In-band restart waits for active turns to finish *before* ``stop()`` begins; distinct from
# ``restart_drain_timeout``, the force-interrupt budget once ``stop()`` runs (short under TimeoutStopSec).
DEFAULT_GATEWAY_RESTART_AFTER_TURN_TIMEOUT = float(DEFAULT_CONFIG["agent"]["restart_after_turn_timeout"])

# Floor under the ``stop()`` drain for cron jobs and api_server (/v1) runs. ``restart_drain_timeout``
# defaults to 0 because interrupting a *chat* turn is cheap and recoverable (user told, session
# resume_pending); an interrupted *cron* run is a permanent failure in jobs.json and an interrupted
# /v1 run fails its waiting caller — a 0s drain silently destroys work.
DEFAULT_GATEWAY_CRON_DRAIN_TIMEOUT = float(DEFAULT_CONFIG["agent"]["cron_drain_timeout"])
# From this many running turns on (0 = never), the ``stop()`` drain ends after that many seconds.
DEFAULT_GATEWAY_BUSY_DRAIN_TURNS = int(DEFAULT_CONFIG["agent"]["busy_drain_turns"])
DEFAULT_GATEWAY_BUSY_DRAIN_TIMEOUT = float(DEFAULT_CONFIG["agent"]["busy_drain_timeout"])
# Watchdog leash held back for post-drain work (interrupt agents, kill subprocesses, mark jobs,
# disconnect adapters). Waiting for cron past that trades a job killed *and recorded* for one
# SIGKILLed mid-write and wedged at ``last_status=running`` forever.
CRON_DRAIN_CLEANUP_RESERVE_S = 10.0
# systemd TimeoutStopSec headroom after the stop-path drain budget, and the floor when that
# budget is still the default immediate (0s) chat drain. Keep in lockstep with generate_systemd_unit().
# See #94759.
SYSTEMD_STOP_HEADROOM_S = 30.0
SYSTEMD_TIMEOUT_STOP_SEC_FLOOR = 60.0

# launchd is the one supervisor whose stop budget the gateway cannot size:
# ``ExitTimeOut`` lives in the plist, and the per-user (gui) domain CLAMPS
# it — measured on macOS 26.6.1: plist 215 → live 60, 90 → 60, 60 → 60,
# 30 → 30. The gateway can only *read* the live value (``launchctl print
# gui/<uid>/<label>`` → ``exit timeout = N``) and fit its SIGTERM-driven
# stop inside it. Draining past it is not "a longer drain" — launchd
# SIGKILLs at N seconds, mid-SQLite-write on a busy restart, which is the
# unclean-exit half of the state.db corruption class (incident 2026-09-19:
# ``restart_drain_timeout: 180`` vs live 60 → SIGKILL at +60s on every
# busy restart).
LAUNCHD_GUI_EXIT_TIMEOUT_CLAMP_S = 60
LAUNCHD_STOP_CLEANUP_RESERVE_S = 15.0
LAUNCHD_HARD_EXIT_RESERVE_S = 10.0
# Time a launchd-timed stop plans to leave unused before its watchdog (see planned_stop_end_s).
LAUNCHD_STOP_SPARE_S = 15.0

# Fallback reserve for a live ``ExitTimeOut`` too small to afford the fixed
# ``LAUNCHD_HARD_EXIT_RESERVE_S``. Subtracting the fixed reserve from such a
# budget yields a near-zero or zero-second watchdog, i.e. hard-exit the
# instant shutdown starts — no drain, no persistence, strictly worse than
# the SIGKILL it is avoiding. A short budget keeps the same shape (most of
# it for work, a slice held back for launchd) at proportional scale.
#
# The reserve is ``min(fixed, budget * FRACTION)``, which makes the armed
# window ``max(budget - fixed, budget * (1 - FRACTION))`` — continuous and
# monotonically non-decreasing in the budget, so a larger ExitTimeOut can
# never arm a smaller window. The two branches cross at
# ``LAUNCHD_HARD_EXIT_RESERVE_S / FRACTION``; 1/3 puts that crossover at 30,
# the smallest clamp launchd actually hands out, so every production clamp
# (30, 60) keeps the full fixed reserve and only genuinely tiny budgets
# scale.
LAUNCHD_SHORT_BUDGET_RESERVE_FRACTION = 1.0 / 3.0
# How far before launchd's SIGKILL the thread watchdog must fire so its
# stack dump + os._exit actually land. The dump is normally sub-second; the
# margin covers a slow disk, not a stderr pipe nobody reads (that blocks it).
LAUNCHD_WATCHDOG_DUMP_MARGIN_S = 2.0

def resolve_launchd_capped_drain(
    drain_timeout: float,
    launchd_exit_timeout_s: float | None,
    *,
    cleanup_reserve_s: float = LAUNCHD_STOP_CLEANUP_RESERVE_S,
    last_teardown_s: float | None = None,
    hard_exit_reserve_s: float = LAUNCHD_HARD_EXIT_RESERVE_S,
) -> float:
    """Clamp a SIGTERM-driven stop drain to what launchd will actually allow.

    ``launchd_exit_timeout_s`` is the live ``exit timeout`` for this job (see
    :func:`read_launchd_exit_timeout_s`); ``None`` means no launchd budget
    applies and the configured drain is returned untouched. Never *extends*
    the drain — an operator who configured a short one keeps it.

    The two reserves are ADDITIVE, not overlapping. The process does not run
    until launchd's SIGKILL at ``exit_timeout``; the shutdown watchdog
    hard-exits ``hard_exit_reserve_s`` earlier (see
    :func:`resolve_launchd_shutdown_watchdog_delay`). Sizing the teardown
    window against the SIGKILL wall therefore over-promises by exactly that
    reserve — at clamp 60 a 45s drain left only 5s before os._exit for a
    teardown allocated 15s, and a recorded 22s teardown got 12s. The drain
    may use at most ``exit_timeout - hard_exit_reserve_s -
    max(cleanup_reserve_s, last_teardown_s)`` so the teardown completes
    before the hard exit that actually fires.
    """

    def _seconds(value: object) -> float:
        try:
            return max(float(value), 0.0)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0

    drain = _seconds(drain_timeout)
    if launchd_exit_timeout_s is None:
        return drain
    try:
        budget = float(launchd_exit_timeout_s)
    except (TypeError, ValueError):
        return drain
    if budget <= 0.0:
        return drain
    hard_exit = resolve_launchd_shutdown_watchdog_delay(
        budget,
        budget,
        signal_driven=True,
        hard_exit_reserve_s=hard_exit_reserve_s,
    )
    # Bound the measured sample HERE, not only at the ledger read, so no
    # caller can starve the drain by handing in an oversized reserve. The
    # reader filters what it loads from disk, but `last_teardown_s` also
    # arrives through `effective_stop_drain_timeout` from a runner
    # attribute, and a sample at or above the actionable ceiling zeroes the
    # drain — dropping every in-flight session with no drain at all while
    # still not making the teardown fit. Falling back to the fixed cleanup
    # reserve is the honest answer: the teardown cannot be reserved for.
    reserve = resolve_stop_teardown_reserve_s(
        budget,
        last_teardown_s=last_teardown_s,
        cleanup_reserve_s=cleanup_reserve_s,
        hard_exit_reserve_s=hard_exit_reserve_s,
    )
    cap = max(hard_exit - reserve, 0.0)
    return min(drain, cap)


def resolve_stop_teardown_reserve_s(
    launchd_exit_timeout_s: float | None,
    *,
    last_teardown_s: float | None = None,
    cleanup_reserve_s: float = LAUNCHD_STOP_CLEANUP_RESERVE_S,
    hard_exit_reserve_s: float = LAUNCHD_HARD_EXIT_RESERVE_S,
) -> float:
    """Seconds of the stop budget held back for the post-drain teardown.

    THE ONE RESERVE for this seam: ``max(cleanup_reserve_s, last_teardown_s)``
    with the measured sample filtered through
    :func:`resolve_max_actionable_teardown_reserve_s`. Every site that needs
    the reserve — the drain cap, the arming leash, the drain deadline, the
    cron leash — calls this rather than re-deriving the ``max()`` and the
    ceiling filter, because a site that re-derives one of the two halves
    drifts from the deadline the process is actually running under (that is
    exactly the #838 defect class).
    """

    def _seconds(value: object) -> float:
        try:
            return max(float(value), 0.0)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0

    measured = _seconds(last_teardown_s)
    ceiling = resolve_max_actionable_teardown_reserve_s(
        launchd_exit_timeout_s, hard_exit_reserve_s=hard_exit_reserve_s
    )
    if ceiling is not None and measured >= ceiling:
        measured = 0.0
    return max(_seconds(cleanup_reserve_s), measured)


def resolve_launchd_shutdown_watchdog_delay(
    watchdog_delay_s: float,
    launchd_exit_timeout_s: float | None,
    *,
    signal_driven: bool,
    hard_exit_reserve_s: float = LAUNCHD_HARD_EXIT_RESERVE_S,
) -> float:
    """Return the hard-exit deadline for a launchd-timed shutdown.

    Signal-driven shutdown must stop itself before launchd's uncatchable
    SIGKILL. The final reserve leaves launchd headroom even when persistence
    or adapter teardown wedges. Other shutdown paths keep their normal
    watchdog leash.

    When the live budget is at or below the fixed reserve (a short but valid
    ``ExitTimeOut`` such as 8s), subtracting it outright would return zero —
    hard-exiting the instant shutdown starts, skipping all drain *and*
    persistence rather than using the time that genuinely exists. Short
    budgets therefore fall back to a proportional reserve, keeping a real
    persistence window on the near side of SIGKILL.
    """
    try:
        watchdog = max(float(watchdog_delay_s), 0.0)
    except (TypeError, ValueError):
        watchdog = 0.0
    if not signal_driven or launchd_exit_timeout_s is None:
        return watchdog
    try:
        launchd_budget = float(launchd_exit_timeout_s)
        reserve = max(float(hard_exit_reserve_s), 0.0)
    except (TypeError, ValueError):
        return watchdog
    if launchd_budget <= 0.0:
        return watchdog
    # The reserve must never consume more of the budget than the
    # proportional fallback would, or a LARGER ExitTimeOut arms a SMALLER
    # window. Gating on ``reserve >= launchd_budget`` left a cliff just
    # above the reserve (budget 10 -> 7.5s armed, but 11 -> 1.0s, 12 ->
    # 2.0s); FleetReview's proposed ``budget - reserve < budget * FRACTION``
    # gate only MOVES that cliff (measured with FRACTION=0.25: budget 13.33
    # -> 9.9975s armed, 13.34 -> 3.34s). A 1s watchdog calls os._exit one
    # second into the stop — before the drain, before agents are
    # interrupted, before the SQLite checkpoint — which is the silent-loss
    # outcome this fallback exists to prevent, and strictly worse than
    # letting launchd escalate at the full budget.
    #
    # Taking the SMALLER of the two reserves makes the armed window
    # ``max(budget - fixed, budget * (1 - FRACTION))``: continuous, and
    # monotonically non-decreasing in the budget (verified over 0.02..80.00
    # in 0.01 steps). Every production clamp is above the crossover, so this
    # is inert there — clamp 30 -> 20.0, clamp 60 -> 50.0, unchanged.
    reserve = min(reserve, launchd_budget * LAUNCHD_SHORT_BUDGET_RESERVE_FRACTION)
    return min(watchdog, max(launchd_budget - reserve, 0.0))


def resolve_max_actionable_teardown_reserve_s(
    launchd_exit_timeout_s: float | None,
    *,
    hard_exit_reserve_s: float = LAUNCHD_HARD_EXIT_RESERVE_S,
) -> float | None:
    """Largest teardown sample worth reserving for under a live budget.

    The teardown reserve is carved out of the drain, so it is bounded by
    the span between the start of the stop and the hard exit:
    ``exit_timeout - hard_exit_reserve_s``. A recorded sample at or above
    that ceiling cannot be honoured — the drain is already zero there — so
    treating it as the reserve buys nothing and costs every in-flight
    session its drain.

    This is the ONLY bound applied to the sample. The watchdog grace is
    deliberately NOT a ceiling here: when the grace is the tighter of the
    two, the right response is to widen the leash to the reserve (see
    :func:`resolve_armed_shutdown_watchdog_delay`), not to discard the
    measurement. Discarding it collapses the promise to the fixed 15s
    cleanup reserve, which is strictly worse than the measurement it
    replaces — at clamp 120 / configured 180 / measured 65 a grace-bounded
    ceiling rejected the sample, giving drain 95 and a 15s window for a
    teardown known to take 65s.

    Returns ``None`` when no launchd budget applies, meaning "no ceiling":
    an unsupervised stop is not racing a SIGKILL.
    """
    if launchd_exit_timeout_s is None:
        return None
    try:
        budget = float(launchd_exit_timeout_s)
    except (TypeError, ValueError):
        return None
    if not (budget > 0.0):
        return None
    return resolve_launchd_shutdown_watchdog_delay(
        budget,
        budget,
        signal_driven=True,
        hard_exit_reserve_s=hard_exit_reserve_s,
    )


def resolve_armed_shutdown_watchdog_delay(
    drain_timeout: float,
    launchd_exit_timeout_s: float | None,
    *,
    signal_driven: bool,
    last_teardown_s: float | None = None,
    cleanup_reserve_s: float = LAUNCHD_STOP_CLEANUP_RESERVE_S,
    grace_s: float | None = None,
    hard_exit_reserve_s: float = LAUNCHD_HARD_EXIT_RESERVE_S,
    elapsed_s: float = 0.0,
) -> float:
    """Wall-clock deadline the shutdown watchdog is actually armed with.

    The single source of truth for the two-step arming the stop path
    performs: an inner leash of ``drain + leash`` (see
    :func:`gateway.shutdown_watchdog.resolve_shutdown_watchdog_delay`),
    then :func:`resolve_launchd_shutdown_watchdog_delay` to pull it back
    inside launchd's budget.

    Extracted so the reserve invariant can be measured against the
    expression ``gateway.run`` really arms, rather than a copy of it
    re-derived in a test. The grace is large (60s by default), so at the
    production clamp (60, gui-domain-clamped) the inner leash loses the
    ``min()`` and the armed deadline is
    ``exit_timeout - hard_exit_reserve_s`` — exactly what
    :func:`resolve_launchd_capped_drain` sizes the teardown window against.

    The leash is ``max(grace, reserve)``, not the bare grace. On a clamp
    high enough for the inner term to bind (system-domain launchd is not
    gui-clamped to 60), a measured teardown ABOVE the grace would otherwise
    be promised a window the watchdog cuts short: at clamp 300 /
    configured 180 / measured 70 the grace-only leash armed at 240 for a
    drain of 180 — a 60s window for a 70s reserve. Widening the leash to
    the reserve honours the measurement instead of discarding it, and it
    can never push the deadline past the hard exit because the outer
    ``min()`` still binds.

    🔴 The reserve comes from :func:`resolve_stop_teardown_reserve_s`, which
    ZEROES a sample at or above :func:`resolve_max_actionable_teardown_
    reserve_s`. For the drain CAP that filter is the point (a sample that
    big cannot be honoured at all); for the leash it narrows the armed
    window rather than widening it — at clamp 300 with a 295s sample the
    leash falls back to ``max(60, 15)`` and the armed deadline moves from
    290 to 240. That is inert in production (``gateway/run.py`` filters the
    ledger read with the same ceiling, so ``_last_shutdown_teardown_s`` is
    ``None`` rather than an over-ceiling number) and its direction is safe
    (earlier hard exit, shorter drain, never past the wall). It is one
    reserve on purpose: a site that re-derives half of the ``max()`` or
    half of the ceiling filter drifts from the deadline the process is
    actually running under, which is the #838 defect class.

    ``elapsed_s`` is the pre-drain cost ALREADY spent when the deadline is
    (re-)computed. The inner leash sizes a RELATIVE drain budget that does
    not begin until the pre-drain phases finish, so at ``elapsed_s = 0``
    (the arming at the top of ``stop()``, before anything is known) the
    armed window silently absorbs that cost and the post-drain teardown
    reserve is what pays for it — finding 4 of the #838 review. Once the
    elapsed is measured, passing it here shifts the inner leash out by
    exactly that much so ``drain + leash`` still fits AFTER the pre-drain
    phases. The outer ``min()`` is unchanged, so this can never reach past
    ``exit_timeout - hard_exit_reserve_s``: on a clamp where the wall
    already binds, a non-zero ``elapsed_s`` is simply absorbed and the
    return value does not move.
    """
    from gateway.shutdown_watchdog import (
        DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S,
        resolve_shutdown_watchdog_delay,
    )

    def _seconds(value: object) -> float:
        try:
            return max(float(value), 0.0)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0

    grace = DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S if grace_s is None else grace_s
    reserve = resolve_stop_teardown_reserve_s(
        launchd_exit_timeout_s,
        last_teardown_s=last_teardown_s,
        cleanup_reserve_s=cleanup_reserve_s,
        hard_exit_reserve_s=hard_exit_reserve_s,
    )
    leash = max(_seconds(grace), reserve)
    return resolve_launchd_shutdown_watchdog_delay(
        _seconds(elapsed_s)
        + resolve_shutdown_watchdog_delay(drain_timeout, grace_s=leash),
        launchd_exit_timeout_s,
        signal_driven=signal_driven,
        hard_exit_reserve_s=hard_exit_reserve_s,
    )


def resolve_stop_drain_deadline_s(
    drain_timeout: float,
    launchd_exit_timeout_s: float | None,
    *,
    signal_driven: bool,
    cleanup_reserve_s: float = LAUNCHD_STOP_CLEANUP_RESERVE_S,
    last_teardown_s: float | None = None,
    hard_exit_reserve_s: float = LAUNCHD_HARD_EXIT_RESERVE_S,
    armed_deadline_s: float | None = None,
) -> float | None:
    """Wall-clock instant (from the start of ``stop()``) the drain must END by.

    THE ONE DEADLINE for this seam. ``None`` means "no absolute deadline
    applies" — not launchd-timed, or not signal-driven — and every caller
    must treat that as fail-open (the configured budget stands untouched).

    The deadline is the ARMED watchdog (the deadline
    :func:`resolve_armed_shutdown_watchdog_delay` hands ``arm_shutdown_
    watchdog``, i.e. the instant ``os._exit`` actually fires) minus the
    post-drain teardown reserve. It is deliberately NOT ``exit_timeout -
    hard_exit_reserve_s - reserve``: those two are equal only when the
    OUTER ``min()`` of the arming expression binds, which is the case at
    the gui-clamped 60 and nowhere else. On a clamp high enough for the
    inner ``drain + max(grace, reserve)`` leash to bind — system-domain
    launchd is not gui-clamped — the armed deadline is EARLIER, and a drain
    fitted to the hard-exit wall runs into the teardown window the watchdog
    does not grant.

    Worked at the motivating geometry (clamp 300, configured 180, measured
    teardown 70, grace 60)::

        effective drain = resolve_launchd_capped_drain(180, 300, 70) = 180
        armed           = min(180 + max(60, 70), 290)                = 250
        deadline        = 250 - 70                                   = 180

    versus the hard-exit derivation's ``290 - 70`` = 220 — 40 seconds of
    drain that would be charged straight to the teardown reserve. At the
    production clamp (60) the outer ``min()`` binds and this returns the
    same 35 the hard-exit derivation did, so it is inert there.

    ``drain_timeout`` is the EFFECTIVE (already launchd-capped) drain, i.e.
    what :func:`effective_stop_drain_timeout` returned, because that is
    what the watchdog was armed from.

    ``armed_deadline_s`` lets the stop path pass the value it ACTUALLY
    armed ``arm_shutdown_watchdog`` with instead of having this function
    recompute it. The recomputation is correct only while the runner state
    the arming read (``_last_shutdown_teardown_s``, the live
    ``ExitTimeOut``) is unchanged; passing the captured value makes the
    deadline provably the armed one rather than a second derivation that
    has to be argued equal. ``gateway.run`` passes it.

    🔴 A caller-supplied ``armed_deadline_s`` is CLAMPED to the same wall
    the recomputation branch is structurally bounded by, because the
    published value is only wall-clamped when the arming itself ran with
    ``signal_driven=True``. An in-band restart (``stop(restart=True)``)
    arms with that flag False, so
    :func:`resolve_launchd_shutdown_watchdog_delay` short-circuits and the
    published deadline is the RAW inner leash (drain 180 + grace 60 = 240
    at clamp 60). If a supervisor SIGTERM then lands mid-stop the handler
    sets ``_stop_requested_by_signal = True``, and the reads below see
    ``signal_driven=True`` together with that stale unclamped 240 —
    yielding a deadline of 225 against an uncatchable SIGKILL at 60, i.e.
    a drain fitted ~190s past the wall. The extend-only re-arm cannot
    rescue it either: the fresh value (50) is EARLIER, so it fails the
    extend-only guard and 240 stays in force. Clamping here is inert on
    every path where the armed value is already inside the wall.
    """
    if not signal_driven or launchd_exit_timeout_s is None:
        return None
    try:
        budget = float(launchd_exit_timeout_s)
    except (TypeError, ValueError):
        return None
    if budget <= 0.0:
        return None
    armed: float | None = None
    if armed_deadline_s is not None:
        try:
            armed = max(float(armed_deadline_s), 0.0)
        except (TypeError, ValueError):
            armed = None
        if armed is not None:
            # Bound the passthrough by the SAME wall the recomputation
            # branch below is structurally bounded by. The published value
            # can be a raw, unclamped inner leash (see the docstring), and
            # a deadline past the hard exit fits the drain past launchd's
            # uncatchable SIGKILL. Inert whenever the armed value is
            # already inside the wall, which is every non-raced path.
            armed = min(
                armed,
                resolve_launchd_shutdown_watchdog_delay(
                    budget,
                    budget,
                    signal_driven=True,
                    hard_exit_reserve_s=hard_exit_reserve_s,
                ),
            )
    if armed is None:
        armed = resolve_armed_shutdown_watchdog_delay(
            drain_timeout,
            budget,
            signal_driven=True,
            last_teardown_s=last_teardown_s,
            cleanup_reserve_s=cleanup_reserve_s,
            hard_exit_reserve_s=hard_exit_reserve_s,
        )
    reserve = resolve_stop_teardown_reserve_s(
        budget,
        last_teardown_s=last_teardown_s,
        cleanup_reserve_s=cleanup_reserve_s,
        hard_exit_reserve_s=hard_exit_reserve_s,
    )
    return max(armed - reserve, 0.0)


def resolve_elapsed_adjusted_drain(
    drain_timeout: float,
    launchd_exit_timeout_s: float | None,
    *,
    signal_driven: bool,
    elapsed_s: float,
    cleanup_reserve_s: float = LAUNCHD_STOP_CLEANUP_RESERVE_S,
    last_teardown_s: float | None = None,
    hard_exit_reserve_s: float = LAUNCHD_HARD_EXIT_RESERVE_S,
    armed_deadline_s: float | None = None,
) -> float:
    """Fit a launchd-timed drain inside the deadline the pre-drain phases left.

    Consumes THE ONE DEADLINE (:func:`resolve_stop_drain_deadline_s`); it
    derives no arithmetic of its own. That deadline is the ARMED watchdog
    minus the teardown reserve — the armed value is what actually calls
    ``os._exit``, and fitting against ``exit_timeout -
    hard_exit_reserve_s`` instead was the #838 defect: on any clamp where
    the inner leash binds the drain overran into the teardown window (clamp
    300 / configured 180 / measured 70: deadline 220 against an armed 250,
    so every second of pre-drain elapsed was charged to a 70s reserve).

    ``stop()`` runs against an ABSOLUTE wall measured from its own start.
    The drain does not start at zero — it starts at ``elapsed_s``, after
    the pre-drain phases: secondary-profile reconnect cancellation (up to
    the adapter disconnect timeout), the per-session shutdown
    notifications (a sequential ``await adapter.send`` each, no per-send
    timeout), the boot-resume cancellation and the pre-drain
    ``resume_pending`` marking (SQLite writes plus notify sends). What
    remains for it is therefore ``deadline - elapsed_s``, and the drain
    is whichever of that and the configured budget is SMALLER::

        drain = min(configured_drain, deadline - elapsed_s)

    Worked examples at the production clamp (60), ``hard_exit_reserve_s``
    10, teardown reserve 15 -> ``deadline`` 35 (the outer ``min()`` binds
    there, so the armed and hard-exit derivations agree):

    * configured 45, elapsed 12 -> ``min(45, 35 - 12)`` = **23**. The
      deadline binds; the elapsed genuinely costs the drain.
    * configured 20, elapsed 12 -> ``min(20, 35 - 12)`` = **20**, NOT
      ``20 - 12`` = 8. The operator's 20s still fits (12 + 20 = 32 <= 35),
      so it stands in full.

    That second row is the bug this replaced. Subtracting the elapsed
    from the drain unconditionally treats the launchd budget as a mere
    boolean gate and charges the elapsed twice whenever the configured
    drain already fits in the remaining window — dropping in-flight
    sessions early while the supervisor window sits idle (measured over
    43,920 geometries: 41.5% over-subtracted, worst case 60s of drain
    discarded at clamp 300). Taking the ``min`` keeps the teardown
    reserve exactly as honest while never spending headroom that exists.

    Only applies to launchd-timed signal stops: every other path has no
    absolute supervisor deadline to preserve headroom against, so its
    configured drain stands untouched. The cron branch consumes the same
    deadline via :func:`resolve_cron_drain_budget` (``deadline_s=...``).
    Not ``watchdog_delay=`` — that is the OLD second derivation this
    retires, and ``resolve_cron_drain_budget`` reaches it only in its
    ``else`` branch.
    """

    def _seconds(value: object) -> float:
        try:
            return max(float(value), 0.0)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0

    drain = _seconds(drain_timeout)
    deadline = resolve_stop_drain_deadline_s(
        drain,
        launchd_exit_timeout_s,
        signal_driven=signal_driven,
        cleanup_reserve_s=cleanup_reserve_s,
        last_teardown_s=last_teardown_s,
        hard_exit_reserve_s=hard_exit_reserve_s,
        armed_deadline_s=armed_deadline_s,
    )
    if deadline is None:
        return drain
    # Fail open on an unreadable elapsed: the whole point of the deadline is
    # to spend a KNOWN pre-drain cost. With no usable reading there is
    # nothing to charge, and silently fitting the drain to the bare deadline
    # would shorten it on a measurement fault rather than a real cost.
    try:
        elapsed = max(float(elapsed_s), 0.0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return drain
    return max(min(drain, deadline - elapsed), 0.0)


def effective_stop_drain_timeout(runner: object) -> float:
    """Drain budget for the stop in progress on ``runner``.

    Signal-driven stops under launchd are timed by launchd's live
    ``ExitTimeOut`` (``runner._launchd_exit_timeout_s``, set at boot);
    everything else — in-band SIGUSR1 restart after the turn, ``--replace``
    takeover, tests — keeps the configured drain. Duck-typed and
    getattr-guarded on purpose: shutdown-path tests drive ``_stop_impl``
    from bare doubles that are not ``GatewayRunner`` instances.
    """
    drain = getattr(runner, "_restart_drain_timeout", DEFAULT_GATEWAY_RESTART_DRAIN_TIMEOUT)
    if not getattr(runner, "_stop_requested_by_signal", False):
        return drain
    return resolve_launchd_capped_drain(
        drain,
        getattr(runner, "_launchd_exit_timeout_s", None),
        last_teardown_s=getattr(runner, "_last_shutdown_teardown_s", None),
    )


def planned_stop_end_s(runner: object, armed_s: float) -> float:
    """When the stop in progress on ``runner`` plans to be over, ``armed_s`` being its watchdog's deadline
    (both in seconds from the start of ``stop()``).

    The drain waits its whole budget while a turn runs, and the phases after it use what is left, however
    early the drain ended. Planned against the watchdog itself, every busy stop ended 1 to 4 s before the
    hard exit (12-27 to 12-28: five of five, 46.3 to 49.3 s of 50 s), so one slow step more cut it off. The
    watchdog stays where it is. The spare is at most half of what the drain has, so a short ``ExitTimeOut``
    or a slow last teardown does not end the drain at once. A stop launchd does not time keeps ``armed_s``.
    """
    budget = getattr(runner, "_launchd_exit_timeout_s", None)
    if not getattr(runner, "_stop_requested_by_signal", False) or not budget:
        return armed_s
    reserve = resolve_stop_teardown_reserve_s(
        budget, last_teardown_s=getattr(runner, "_last_shutdown_teardown_s", None))
    return armed_s - min(LAUNCHD_STOP_SPARE_S, max(armed_s - reserve, 0.0) / 2)


_LAUNCHD_EXIT_TIMEOUT_RE = re.compile(r"^\s*exit timeout\s*=\s*(\d+)\s*$", re.MULTILINE)


def parse_launchd_exit_timeout(print_output: object) -> float | None:
    """Extract ``exit timeout = N`` from ``launchctl print`` output."""
    match = _LAUNCHD_EXIT_TIMEOUT_RE.search(str(print_output or ""))
    if match is None:
        return None
    return float(match.group(1))


def launchd_job_label(environ: Mapping[str, str] | None = None) -> str | None:
    """The ``ai.hermes.*`` launchd job label in *environ*, or ``None`` (no darwin gate).

    launchd stamps ``XPC_SERVICE_NAME`` only on the job process it spawns. The generated plist
    runs the stderr-timestamp wrapper there, so the gateway grandchild reads ``XPC_SERVICE_NAME=0``
    and finds its label only in the wrapper's re-export, ``HERMES_LAUNCHD_LABEL``. Both go through
    the same ``ai.hermes`` predicate: app-coalition labels (``application.<bundle>…``, exported
    into IDE integrated terminals) are not our job. ONE seam for every reader of launchd identity
    (drain cap, restart route, control-socket supervisor declaration).
    """
    env = os.environ if environ is None else environ
    for var in ("XPC_SERVICE_NAME", LAUNCHD_LABEL_ENV):
        label = str(env.get(var, "") or "").strip()
        if label.startswith("ai.hermes"):
            return label
    return None


def launchd_service_label(environ: Mapping[str, str] | None = None, *, platform: str = sys.platform) -> str | None:
    """Return this process's ``ai.hermes.*`` launchd job label, or ``None`` off darwin.

    ``launchctl print`` reports ``exit timeout = 1`` for app-coalition labels — treating those as
    a budget would cap the drain to 0 for a gateway Ctrl+C'd in an IDE terminal, hence the
    predicate in :func:`launchd_job_label`. ``platform`` is data so the mapping logic is testable
    on any host.
    """
    if platform != "darwin":
        return None
    return launchd_job_label(environ)


def read_launchd_exit_timeout_s(
    label: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    uid: int | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    platform: str = sys.platform,
) -> float | None:
    """Live ``ExitTimeOut`` (seconds) launchd enforces for this gateway's job.

    Returns ``None`` — meaning "no launchd budget applies" — when the process
    is not launchd-owned (non-darwin, or no ``ai.hermes`` job label — see :func:`launchd_job_label`), ``launchctl`` is missing
    or fails, or the print output carries no ``exit timeout`` line. Callers
    must treat ``None`` as fail-open: the configured drain stands unchanged.
    """
    label = label or launchd_service_label(environ, platform=platform)
    if not label:
        return None
    if uid is None:
        getuid = getattr(os, "getuid", None)  # absent on Windows; label is None there anyway
        if getuid is None:
            return None
        uid = getuid()
    domain = "system" if uid == 0 else f"gui/{uid}"
    try:
        proc = run(
            ["launchctl", "print", f"{domain}/{label}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    return parse_launchd_exit_timeout(proc.stdout)



def effective_stop_watchdog_delay(runner: object, watchdog_delay: float) -> float:
    """Thread-watchdog leash for the stop in progress on ``runner``.

    ``watchdog_delay`` is the supervisor-agnostic leash (effective drain +
    grace). Under launchd a signal-driven stop is SIGKILLed at the live
    ``ExitTimeOut`` — with a 60s budget the default leash (50 + 60 = 110s)
    can never fire, so the forensic stack dump and ``os._exit`` the watchdog
    exists for are lost. Clamp the leash to ``ExitTimeOut -
    LAUNCHD_WATCHDOG_DUMP_MARGIN_S`` so the dump lands before SIGKILL. Same
    duck-typing / fail-open rules as :func:`effective_stop_drain_timeout`.
    """
    leash = _seconds(watchdog_delay)
    if not getattr(runner, "_stop_requested_by_signal", False):
        return leash
    return resolve_launchd_capped_drain(
        leash, getattr(runner, "_launchd_exit_timeout_s", None), cleanup_reserve_s=LAUNCHD_WATCHDOG_DUMP_MARGIN_S,
    )


_TRUTHY = {"1", "true", "yes", "on"}


def is_global_startup_conflict(error_code: str | None) -> bool:
    """True when an adapter's fatal error is a single-writer ownership conflict.

    Adapters emit ``{scope}_lock`` with ``retryable=True`` so a *mid-run* reconnect can
    recover; at startup a live foreign holder is a configuration conflict (two gateways
    cannot poll one token), not a transient blip.  Matches by error CODE only, never text.

    ``BasePlatformAdapter._acquire_platform_lock`` emits ``{scope}_lock`` with ``retryable=True`` on
    purpose: a *mid-run* reconnect must be able to recover once the live holder exits or a stale record is
    cleared (#54167). This matches by error CODE only (the ``{scope}_lock`` / ``lock_conflict`` families
    every adapter emits for scoped-lock and identity conflicts), never by message text.
    """
    code = (error_code or "").strip().lower()
    return bool(code) and (code == "lock_conflict" or code.endswith("_lock"))


def is_foreign_startup_conflict(adapter: object) -> bool:
    """True when an adapter's current fatal is a global startup conflict that is NOT stamped as a
    lock held on this home: the ownership conflict that exits 78 at startup or parks a secondary
    (#83183). Unknown provenance (no stamp) counts as foreign.

    A ``{scope}_lock`` held on this process's launch home is excluded (#131875). A supervised
    restart (launchd ``kickstart -k``, systemd, s6) can start the replacement while the old
    gateway still drains and holds the platform lock, and exit 78 there means no gateway runs at
    all. The adapter keeps its retry and the reconnect watcher takes the lock once it is
    released. ``_acquire_platform_lock`` stamps the exact fatal code it set, so a later,
    different fatal never inherits an old stamp."""
    code = getattr(adapter, "fatal_error_code", None)
    return is_global_startup_conflict(code) and code != getattr(adapter, "_platform_lock_own_home_code", None)


def is_gateway_supervisor_process(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether this gateway process is owned by a supervisor that RESTARTS it.

    Selects the exit-75 restart route, so only markers of a manager with a restart policy count:
    systemd ``INVOCATION_ID``, launchd ``XPC_SERVICE_NAME`` (or the wrapper-forwarded
    ``HERMES_LAUNCHD_LABEL`` the grandchild sees), the s6 sentinel, or the explicit
    ``--external-supervisor`` opt-in. ``XPC_SERVICE_NAME=application.<bundle>...`` is the app
    coalition a macOS terminal (VS Code, iTerm) exports to its shells: nothing relaunches a gateway
    started there. Any other label counts, so a hand-written plist keeps its restart route. The
    generalized ``HERMES_SUPERVISED_CHILD`` launcher marker is deliberately NOT read here: the
    Windows Scheduled-Task launcher sets it without a restart policy (#113670), and routing its
    ``/restart`` through exit 75 would leave the gateway dead.
    """
    env = os.environ if environ is None else environ
    xpc_service = str(env.get("XPC_SERVICE_NAME", "") or "").strip()
    launchd_job = xpc_service not in ("", "0") and not xpc_service.startswith("application.")
    return bool(env.get("INVOCATION_ID") or env.get("HERMES_S6_SUPERVISED_CHILD") or launchd_job
                or launchd_job_label(env)
                or str(env.get(EXTERNAL_GATEWAY_SUPERVISOR_ENV, "")).strip().lower() in _TRUTHY)


def is_supervised_gateway_launch(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether this gateway was launched by a generated service/launcher rather than a shell.

    Superset of :func:`is_gateway_supervisor_process` that also honours ``HERMES_SUPERVISED_CHILD``,
    the marker every generated launcher exports (systemd unit, launchd plist, s6 run script, Windows
    Scheduled Task — see ``hermes_cli.main._apply_profile_override``). This is the identity the
    self-targeting guards key on: a kill or lifecycle command issued from inside such a gateway takes
    down the process hosting the caller with nobody at a terminal to bring it back (#113667).
    """
    env = os.environ if environ is None else environ
    if env.get("HERMES_SUPERVISED_CHILD"):
        return True
    return is_gateway_supervisor_process(environ)


def is_container_restart_context() -> bool:
    """In a container (Docker/Podman) the detached setsid restart path dies with the cgroup,
    so exit-75 service restart is the only viable path.  Own function so tests can mock it."""
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def _seconds(value: object, fallback: float = 0.0) -> float:
    """Non-negative float, or ``fallback`` on non-numeric input."""
    try:
        return max(float(value), 0.0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback


def _parse_timeout_keeping_zero(raw: object, default: float, *, finite: bool = False) -> float:
    """Parse a timeout where ``0`` is a deliberate disable (must NOT fall through
    to ``default``), unlike None / blank / non-numeric (/ non-finite) input."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return default if finite and not math.isfinite(value) else max(0.0, value)


def parse_restart_drain_timeout(raw: object) -> float:
    """Parse a configured drain timeout; falsy (incl. ``0``) falls back to the shared default."""
    return _parse_timeout_keeping_zero(raw or None, DEFAULT_GATEWAY_RESTART_DRAIN_TIMEOUT)


def parse_restart_after_turn_timeout(raw: object) -> float:
    """Parse the after-turn wait cap for in-band restart (``0`` = legacy immediate drain)."""
    return _parse_timeout_keeping_zero(raw, DEFAULT_GATEWAY_RESTART_AFTER_TURN_TIMEOUT)


def parse_cron_drain_timeout(raw: object) -> float:
    """Parse the cron/api_server drain floor (``0`` = opt out; both interrupted on the chat budget).

    ``0`` is a deliberate opt-out — cron and api_server (/v1) work is then interrupted on the same budget as chat work, the
    pre-#82161 behaviour — and must not fall through to the default, unlike empty/missing input.
    """
    return _parse_timeout_keeping_zero(raw, DEFAULT_GATEWAY_CRON_DRAIN_TIMEOUT)


def parse_signal_interrupt_grace_timeout(raw: object) -> float:
    """Parse the unexpected-signal post-interrupt grace timeout."""
    return _parse_timeout_keeping_zero(raw, DEFAULT_GATEWAY_SIGNAL_INTERRUPT_GRACE_TIMEOUT, finite=True)


def resolve_cron_drain_budget(
    drain_timeout: float, cron_drain_timeout: float, *, watchdog_delay: float, elapsed: float = 0.0,
    cleanup_reserve_s: float = CRON_DRAIN_CLEANUP_RESERVE_S,
    deadline_s: float | None = None,
) -> float:
    """Seconds the stop drain may wait on in-flight cron and api_server (/v1) work.

    The configured floor is clamped to what this process can actually honour.
    The shutdown watchdog hard-exits at ``watchdog_delay`` and the service
    manager's ``TimeoutStopSec`` is sized from the full stop budget (drain
    vs cron floor + cleanup reserve, plus headroom — see
    ``resolve_systemd_timeout_stop_sec``), so waiting past that leash
    (minus ``cleanup_reserve_s`` for the teardown that follows the drain)
    would swap a cleanly-interrupted job for a SIGKILL that leaves it
    wedged mid-run — strictly worse than the bug being fixed.

    ``deadline_s`` is THE ONE DEADLINE from
    :func:`resolve_stop_drain_deadline_s` — the absolute instant (measured
    from the start of ``stop()``) the drain must END by. When it is
    supplied it REPLACES the ``watchdog_delay``/``cleanup_reserve_s``
    derivation entirely, and the ceiling becomes exactly the
    ``deadline - elapsed`` that :func:`resolve_elapsed_adjusted_drain`
    fits the non-cron drain to. Passing it is how the cron branch stops
    being a second derivation.

    That re-derivation was the #838 defect: the cron leash clamped to the
    RAW ``ExitTimeOut`` (launchd's SIGKILL wall) rather than the armed
    hard-exit instant, and held back only the 10s
    ``CRON_DRAIN_CLEANUP_RESERVE_S`` instead of
    ``max(LAUNCHD_STOP_CLEANUP_RESERVE_S, last_teardown_s)`` — so three
    statements after the drain was fitted to the deadline, the cron path
    raised it back to the hard-exit instant and consumed the whole
    teardown reserve (clamp 60 / cron floor 30 / elapsed 20: the drain
    resolver returned 15, the cron branch returned 30, i.e. +50s absolute,
    exactly when ``os._exit`` fires).

    Never returns less than ``drain_timeout``: the cron floor only ever
    extends the wait, so an operator who deliberately configured a long
    ``restart_drain_timeout`` keeps it. With ``deadline_s`` supplied that
    is not a loophole — ``drain_timeout`` is itself already fitted to the
    same deadline by :func:`resolve_elapsed_adjusted_drain`, so the
    ``max()`` cannot reach past it.

    🔴 The floor CAN collapse to zero, on purpose. ``deadline_s`` already
    has the full teardown reserve
    (:func:`resolve_stop_teardown_reserve_s`) subtracted, so when a large
    measured teardown plus the pre-drain elapsed consume the whole window
    the ceiling goes negative and no cron wait is granted::

        budget 60, last_teardown_s 45, configured 180, floor 30, elapsed 8
        reserve   = max(15, 45)             = 45
        capped    = min(180, 50 - 45)       =  5
        armed     = min(5 + max(60, 45), 50)= 50
        deadline  = 50 - 45                 =  5
        ceiling   = 5 - 8                   = -3   -> cron 0

    That is not a regression against the old ``watchdog_delay`` branch's
    30 — it is the point. At elapsed 8 with ``os._exit`` at 50 and a
    teardown known to need 45 there is no window for BOTH a cron wait and
    the teardown, and the module's own rationale
    (``CRON_DRAIN_CLEANUP_RESERVE_S``) settles which one wins: waiting
    past the reserve "trades a job that is killed *and recorded* for one
    that is SIGKILLed mid-write and stays wedged at ``last_status=running``
    forever". Note the non-cron drain collapses to 0 at the same geometry,
    so this is consistent rather than cron-specific: the deadline has
    already passed, and any positive floor here would be arithmetic past
    the wall. Pinned by
    ``test_cron_floor_collapses_to_zero_when_the_teardown_eats_the_window``.
    """
    drain = _seconds(drain_timeout)
    floor = _seconds(cron_drain_timeout)
    if floor <= 0.0:
        return drain
    if deadline_s is not None:
        # THE ONE DEADLINE binds. No watchdog_delay/cleanup_reserve_s
        # arithmetic here — that second derivation is the defect.
        ceiling = _seconds(deadline_s) - _seconds(elapsed)
    else:
        ceiling = (
            _seconds(watchdog_delay)
            - _seconds(elapsed)
            - _seconds(cleanup_reserve_s, CRON_DRAIN_CLEANUP_RESERVE_S)
        )
    return max(drain, min(floor, ceiling))


def resolve_systemd_timeout_stop_sec(
    drain_timeout: float, cron_drain_timeout: float = DEFAULT_GATEWAY_CRON_DRAIN_TIMEOUT, *,
    cleanup_reserve_s: float = CRON_DRAIN_CLEANUP_RESERVE_S, headroom_s: float = SYSTEMD_STOP_HEADROOM_S,
    floor_s: float = SYSTEMD_TIMEOUT_STOP_SEC_FLOOR,
) -> int:
    """Seconds systemd ``TimeoutStopSec`` must cover: the stop path may first wait
    ``cron_drain_timeout`` + ``cleanup_reserve_s`` for cron and api_server work, so sizing from the chat drain
    alone lets systemd SIGKILL an in-budget drain.  A zero cron timeout is an opt-out.

    ``restart_drain_timeout`` is only the chat-turn interrupt budget (default 0). See #94759.
    """
    drain = _seconds(drain_timeout)
    cron = _seconds(cron_drain_timeout)
    cron_budget = (cron + _seconds(cleanup_reserve_s)) if cron > 0.0 else 0.0
    return int(max(_seconds(floor_s), max(drain, cron_budget) + _seconds(headroom_s)))


# ``--replace`` takeover: how long the NEW gateway waits for the OLD one to
# finish its graceful stop before escalating SIGTERM → SIGKILL. Must cover
# the same stop budget systemd's TimeoutStopSec covers, or a busy restart
# SIGKILLs the old process mid-drain / mid-SQLite-write (state.db
# corruption, incident 2026-09-16). The 10s historical floor is kept as the
# minimum so an idle gateway still cycles fast.
REPLACE_TAKEOVER_GRACE_FLOOR_S = 10.0
REPLACE_TAKEOVER_GRACE_HEADROOM_S = 30.0


def resolve_replace_takeover_grace_s(
    drain_timeout: float,
    cron_drain_timeout: float = DEFAULT_GATEWAY_CRON_DRAIN_TIMEOUT,
    *,
    cleanup_reserve_s: float = CRON_DRAIN_CLEANUP_RESERVE_S,
    headroom_s: float = REPLACE_TAKEOVER_GRACE_HEADROOM_S,
    floor_s: float = REPLACE_TAKEOVER_GRACE_FLOOR_S,
) -> float:
    """Seconds ``--replace`` waits for the old gateway before SIGKILL.

    Same budget model as :func:`resolve_systemd_timeout_stop_sec` (drain vs
    cron+reserve, plus headroom, floored) so the two supervisors agree on
    when a stop is "stuck" versus merely draining. Returns a float so the
    caller can poll on a monotonic deadline.
    """
    return float(
        resolve_systemd_timeout_stop_sec(
            drain_timeout,
            cron_drain_timeout,
            cleanup_reserve_s=cleanup_reserve_s,
            headroom_s=headroom_s,
            floor_s=floor_s,
        )
    )


def resolve_restart_exit_wait_budget(
    drain_timeout: float, after_turn_timeout: float, cron_drain_timeout: float, *, headroom: float = 15.0,
) -> float:
    """Seconds a CLI waits for the gateway PID to exit after SIGUSR1: the in-band after-turn
    deferral, then the longest supervisor stop envelope — the one systemd's ``TimeoutStopSec`` is
    sized from (cron drain + cleanup reserve, supervisor headroom, floor; #94759) — then
    observer ``headroom``.

    A non-finite drain means "wait indefinitely", not a crash in the integer envelope.
    """
    if not all(math.isfinite(_seconds(value)) for value in (drain_timeout, cron_drain_timeout)):
        return math.inf
    return _seconds(after_turn_timeout) + resolve_systemd_timeout_stop_sec(drain_timeout, cron_drain_timeout) + _seconds(headroom)
