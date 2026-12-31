"""Startup loop guards, separate from the gateway startup coordinator."""
import asyncio
import logging

from gateway.loop_lag import LoopLagMeter
from gateway.object_count import start_object_counter
from gateway.run_shutdown import _log_suppressed
from gateway.shutdown_watchdog import (
    DEFAULT_LIVENESS_STARVATION_LOAD_FACTOR, DEFAULT_LIVENESS_STARVATION_MAX_HOLD_S,
    DEFAULT_LOOP_WATCHDOG_INTERVAL_S, DEFAULT_LOOP_WATCHDOG_MAX_STRIKES,
    DEFAULT_LOOP_WATCHDOG_TIMEOUT_S,
)
from hermes_cli.mem_trim import DEFAULT_FULL_COLLECTION_THRESHOLD, set_full_collection_threshold

logger = logging.getLogger("gateway.run")


def start_loop_liveness_guards(self, loop: asyncio.AbstractEventLoop) -> None:
    """Arm the lag meter, the selector floor and the out-of-loop watchdog before adapters. The last two are
    disabled entirely with ``gateway.loop_watchdog: false`` in config.yaml (config-only knob).

    See #69089.
    """
    set_full_collection_threshold(getattr(
        getattr(self, "config", None), "gc_full_collection_threshold", DEFAULT_FULL_COLLECTION_THRESHOLD))
    from gateway.shutdown_watchdog import _arm_loop_floor_timer, start_loop_liveness_watchdog
    from gateway.run import _load_gateway_config
    from hermes_state_loop_guard import install_from_config
    install_from_config(_load_gateway_config())  # gateway.sessiondb_loop_guard (debug, default off)
    if getattr(self, "_loop_lag_meter", None) is None:
        with _log_suppressed(logging.DEBUG, "Failed to arm gateway loop lag meter", exc_info=True):
            self._loop_lag_meter = LoopLagMeter(loop)
    config = getattr(self, "config", None)
    if getattr(self, "_object_counter", None) is None:
        self._object_counter = start_object_counter(config)
    if config is not None and not getattr(config, "loop_watchdog", True):
        return
    if getattr(self, "_loop_floor_timer_handle", None) is None:
        with _log_suppressed(logging.DEBUG, "Failed to arm gateway loop floor timer", exc_info=True):
            self._loop_floor_timer_handle = _arm_loop_floor_timer(loop)
    watchdog = getattr(self, "_loop_liveness_watchdog", None)
    if watchdog is None or not watchdog.is_alive():
        try:
            # getattr defaults cover config=None test paths; loaded values are already clamped.
            self._loop_liveness_watchdog = start_loop_liveness_watchdog(
                loop,
                probe_interval=float(getattr(
                    config, "loop_watchdog_probe_interval_s", DEFAULT_LOOP_WATCHDOG_INTERVAL_S
                )),
                probe_timeout=float(getattr(
                    config, "loop_watchdog_probe_timeout_s", DEFAULT_LOOP_WATCHDOG_TIMEOUT_S
                )),
                max_strikes=int(getattr(
                    config, "loop_watchdog_max_strikes", DEFAULT_LOOP_WATCHDOG_MAX_STRIKES
                )),
                # Fork: hold the exit-75 verdict while the host is load-starved (gateway.config).
                starvation_load_factor=float(getattr(
                    config, "liveness_starvation_load_factor", DEFAULT_LIVENESS_STARVATION_LOAD_FACTOR
                )),
                starvation_max_hold_s=float(getattr(
                    config, "liveness_starvation_max_hold_s", DEFAULT_LIVENESS_STARVATION_MAX_HOLD_S
                )),
                # Record in-flight turns before the hard exit (r31 G, t_2f8b03ac).
                pre_exit=self._record_abandoned_turns_before_watchdog_exit,
                # Logged if that record outlives its bound (t_7bc6400c).
                pre_exit_report=self._watchdog_pre_exit_report,
            )
        except Exception:
            logger.debug("Failed to start gateway loop liveness watchdog", exc_info=True)


def stop_loop_liveness_guards(self) -> None:
    """Disarm lifetime liveness guards before shutdown can load the loop — including the
    heartbeat writer, which would otherwise make a draining gateway look healthy to probes."""
    for attr, method, what in (
        ("_loop_liveness_watchdog", "stop", "stop gateway loop liveness watchdog"),
        ("_loop_floor_timer_handle", "cancel", "cancel gateway loop floor timer"),
        ("_loop_lag_meter", "stop", "stop gateway loop lag meter"),
        ("_object_counter", "stop", "stop gateway object counter"),
        ("_loop_heartbeat_task", "cancel", "cancel gateway loop heartbeat task"),
    ):
        guard = getattr(self, attr, None)
        setattr(self, attr, None)
        if guard is not None:
            with _log_suppressed(logging.DEBUG, "Failed to %s", what, exc_info=True):
                getattr(guard, method)()
