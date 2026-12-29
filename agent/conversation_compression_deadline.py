"""Compression time limits: the configured idle and total limits, and the fence deadline shared live
with the summary stream (sibling of ``conversation_compression``).

Compression waits a total time limit for its summary. That limit stops a summary that trickles
out a token at a time; on a laptop GPU, reading a 150K-token conversation alone can take longer
than the whole limit. Time llama-server spends reading the prompt therefore pushes the fence
deadline back (``CompressionCommitFence.extend_deadline``), and hosts read the deadline from the
fence instead of adding the configured limit to the time they started waiting.
"""

from __future__ import annotations

import contextlib
import logging
import math
import threading
import time
from collections.abc import Iterator
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Callable, Optional

from agent import sleep_clock
from agent.build_stage_clock import BuildStageClock
from agent.proxy_bypass import is_loopback_host, split_host_port

if TYPE_CHECKING:
    from agent.conversation_compression import CompressionCommitFence

# The facade's logger name, so log consumers keep one source (as in conversation_compression_codex).
logger = logging.getLogger("agent.conversation_compression")

# Defaults for the in-agent progress-aware wrap; mirror hermes_cli.config.DEFAULT_CONFIG["compression"] keys.
DEFAULT_CONTEXT_TIMEOUT_SECONDS = 120.0
DEFAULT_CONTEXT_TOTAL_CEILING_SECONDS = 600.0


def resolve_context_compression_timeouts(compression_cfg: Optional[dict] = None) -> tuple[float, float]:
    """Return ``(idle_timeout_seconds, total_ceiling_seconds)``.
    ``idle_timeout_seconds <= 0`` disables the progress-aware wrapper. The ceiling is clamped to at least one
    idle window when the idle budget is positive."""
    idle = DEFAULT_CONTEXT_TIMEOUT_SECONDS
    ceiling = DEFAULT_CONTEXT_TOTAL_CEILING_SECONDS
    explicit_idle = False
    explicit_ceiling = False
    from agent.config_provenance import is_operator_set
    cfg = compression_cfg
    if cfg is None:
        cfg = {}
        with contextlib.suppress(Exception):
            from hermes_cli.config import load_config
            raw = load_config()
            maybe = raw.get("compression", {}) if isinstance(raw, dict) else {}
            cfg = maybe if isinstance(maybe, dict) else {}
    if isinstance(cfg, dict):
        # Explicit 0/negative idle disables; a non-positive ceiling is ignored.
        with contextlib.suppress(TypeError, ValueError):
            if cfg.get("context_timeout_seconds") is not None:
                idle = float(cfg["context_timeout_seconds"])
                # Count it as EXPLICIT only when the operator actually chose it. load_config()
                # deep-merges DEFAULT_CONFIG, which ships context_timeout_seconds=120, so the key is
                # ALWAYS present: inferring intent from presence made every default look operator-set
                # and left the reconciler's explicit-honoured branch permanently engaged (what made
                # PR #528's timeout floor inert in production, measured 2026-08-10).
                explicit_idle = is_operator_set(
                    cfg, "context_timeout_seconds", "compression", "context_timeout_seconds",
                )
        with contextlib.suppress(TypeError, ValueError):
            if cfg.get("context_total_ceiling_seconds") is not None:
                parsed = float(cfg["context_total_ceiling_seconds"])
                if parsed > 0:
                    ceiling = parsed
                # Same provenance rule: only an OPERATOR-set value is honoured verbatim; the shipped
                # default stays eligible for the fallback-admitting lift in reconcile_ceiling().
                explicit_ceiling = is_operator_set(
                    cfg, "context_total_ceiling_seconds", "compression", "context_total_ceiling_seconds",
                )
    # The outer no-progress watchdog must never be TIGHTER than the inner auxiliary deadline it
    # wraps. When it is, the watchdog abandons the worker before the aux call can fail, call_llm
    # never raises, and the configured fallback chain (which only engages on an exception) becomes
    # structurally unreachable. An explicitly configured value is honoured verbatim (hermetic tests
    # pin tiny values, and an operator who names a number means it); only the DEFAULT is lifted.
    # This is the fork's reconciler; it subsumes upstream's #114594 idle clamp to the aux budget.
    from agent.compression_timeout_floor import reconcile_timeouts

    inner_deadline = None
    try:
        from agent.auxiliary_client import _effective_aux_timeout

        inner_deadline = _effective_aux_timeout("compression", None)
    except Exception:
        # Never let aux-config discovery break timeout resolution; without a known inner deadline
        # the reconciler is a no-op.
        logger.debug(
            "Could not resolve the auxiliary compression deadline; "
            "leaving the no-progress budget at its resolved value.",
            exc_info=True,
        )
    return reconcile_timeouts(
        idle, ceiling, inner_deadline, explicit_idle=explicit_idle, explicit_ceiling=explicit_ceiling,
    )


def _prior_timeout_failures(agent: Any) -> int:
    """Timeout-class failures this session that no healthy summary has cleared yet (type-pinned)."""
    count = getattr(getattr(agent, "context_compressor", None), "_consecutive_timeout_failures", 0)
    return count if isinstance(count, int) and not isinstance(count, bool) else 0


def request_exceeds_model_window(agent: Any, request_tokens: Any) -> Optional[bool]:
    """Whether a ~``request_tokens`` request cannot be sent at all (above the model's context window).
    ``None`` when either side is unknown (no compressor / unresolvable window / no estimate), so callers
    keep their conservative default instead of treating "unknown" as "fits"."""
    window = getattr(getattr(agent, "context_compressor", None), "context_length", None)
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        return None
    if isinstance(request_tokens, bool) or not isinstance(request_tokens, int):
        return None
    return request_tokens > window


def resolve_context_compression_hard_ceiling(compression_cfg: Optional[dict] = None) -> float:
    """``compression.context_hard_ceiling_seconds``: an opt-in outer limit, counted from the moment
    compaction is requested, that prompt reading cannot push back. ``0`` (default) = off."""
    cfg = compression_cfg
    if cfg is None:
        cfg = {}
        with contextlib.suppress(Exception):
            from hermes_cli.config import load_config
            raw = load_config()
            maybe = raw.get("compression", {}) if isinstance(raw, dict) else {}
            cfg = maybe if isinstance(maybe, dict) else {}
    raw_val = cfg.get("context_hard_ceiling_seconds") if isinstance(cfg, dict) else None
    if isinstance(raw_val, bool):
        return 0.0
    with contextlib.suppress(TypeError, ValueError, OverflowError):
        value = float(raw_val or 0)
        return value if math.isfinite(value) and value > 0 else 0.0
    return 0.0


def effective_ceiling(fence: CompressionCommitFence, ceiling: float, wait_started: float) -> float:
    """The total limit for a host that started waiting at *wait_started*: the configured
    *ceiling*, or longer once prompt reading pushed the fence deadline back."""
    deadline = fence.deadline_monotonic
    return ceiling if deadline is None else max(ceiling, deadline - wait_started)


class CompressionClock:
    """Keep absolute host deadlines monotonic, discounting sleep only during loopback calls."""

    def __init__(self, monotonic):
        self.monotonic = monotonic
        # Publish one snapshot to concurrent host polls, including during silent prefill.
        self._state: tuple[float, Callable[[], float] | None, float] = (0.0, None, 0.0)

    def credit(self) -> float:
        saved, sample, start = self._state
        if sample is None:
            return saved
        gap = sample() - start
        # Ignore sampling jitter between the two clock reads.
        return saved + (gap if gap >= 0.1 else 0.0)

    def local_call(self):
        return self._track(lambda: self.monotonic() - sleep_clock.awake_seconds())

    def share_with_waiter(self):
        """Follow this pass's live credit only from the moment the host joins."""
        waiter = _fence_clock.get()
        return waiter._track(self.credit) if waiter is not None else contextlib.nullcontext()

    @contextlib.contextmanager
    def _track(self, sample: Callable[[], float]):
        self._state = (self.credit(), sample, sample())
        try:
            yield
        finally:
            self._state = (self.credit(), None, 0.0)

    @contextlib.contextmanager
    def bind(self):
        token = _fence_clock.set(self)
        try:
            yield
        finally:
            _fence_clock.reset(token)


# The protected provider daemon inherits the caller's copied context.
_fence_clock: ContextVar[CompressionClock | None] = ContextVar("compression_clock", default=None)


@contextlib.contextmanager
def compression_call_clock(base_url: str, task: str | None, monotonic):
    if task != "compression" or not is_loopback_host(split_host_port(base_url)[0]):
        yield monotonic
        return
    clock = _fence_clock.get() or CompressionClock(monotonic)
    with clock.local_call():
        yield sleep_clock.awake_seconds


def compression_attempt_stalled(
    *, commit_fence: Optional[CompressionCommitFence], started_at: float, idle_timeout_seconds: Optional[float] = None
) -> bool:
    """Return whether a pre-commit cancel landed after the stall window.
    An early ``/stop`` stays cooldown-neutral; an interrupt after the inactivity budget counts as a stall so
    the next automatic turn does not blindly retry.

    When the fence (or, without a fence, the attempt clock) has already sat idle for the configured
    compression inactivity budget, the interrupt is a stalled attempt — the same condition the host timeout
    uses — and the next automatic turn must not blindly retry that strategy (#96775).
    """
    idle = idle_timeout_seconds
    if idle is None:
        idle, _ceiling = resolve_context_compression_timeouts()
    try:
        idle = float(idle)
    except (TypeError, ValueError):
        return False
    if idle <= 0:
        return False
    if commit_fence is not None:
        try:
            return float(commit_fence.seconds_since_progress()) >= idle
        except Exception:
            return False
    try:
        return (time.monotonic() - float(started_at)) >= idle
    except (TypeError, ValueError):
        return False


# The attempt whose engine runs in this context, for the functions a context engine calls below.
_active_fence: ContextVar[CompressionCommitFence | None] = ContextVar("compression_fence", default=None)


def note_local_progress(stage: str | None = None) -> None:
    """A context engine's own work moved forward: restart the attempt's idle limit. *stage* names and times the work
    that starts now. No-op outside a compression."""
    fence = _active_fence.get()
    if fence is None:
        return
    if stage is None or fence.stages is None:
        fence.touch_local_progress(stage)
    else:
        fence.stages.enter(stage)


def waiting_for_summary_model(route_info: dict[str, str] | None = None) -> contextlib.AbstractContextManager[None]:
    """Around every provider call a context engine makes while it compacts. A timeout inside it is the model's, so
    the host tries its fallback; the same silence outside it is the gateway's own work. *route_info* is the dict the
    call gives ``call_llm``, which keeps the route it is asking in it."""
    fence = _active_fence.get()
    if fence is None or fence.stages is None:
        return contextlib.nullcontext()
    return fence.stages.waiting_for_model(route_info)


def skips_stall_retry(agent: Any, fence: CompressionCommitFence | None) -> bool:
    """True, with one WARNING, when a model stalled and the engine does not read the route a stall retry pins: the
    retry would ask the route that just stalled again. Counting these lines decides whether LCM gets its own route
    retry (t_5f4f39ef)."""
    from agent.context_engine import ContextEngine

    engine = agent.context_compressor if agent is not None else None
    if fence is None or fence.stalled_step or not isinstance(engine, ContextEngine) or engine.reads_pinned_summary_route:
        return False
    logger.warning(
        "Compression stall retry skipped (t_5f4f39ef): engine=%s does not read a pinned summary route; "
        "stalled route=%s, silent for %.0fs", engine.name,
        (fence.stages.asked_routes() if fence.stages is not None else "") or "unknown", fence.seconds_since_progress())
    return True


def stall_cause(local_step: str) -> str:
    """What was silent when the idle limit passed, for the timeout messages."""
    if local_step:
        return f"because the gateway's own step '{local_step}' ran past the idle limit"
    return "with no output from the summary model"


class HostStages:
    """The steps of one compression attempt: each restarts the idle limit and is timed, in one
    ``PHASE=compression_stages`` line per attempt of a second or more, also when it was dropped."""

    def __init__(self, fence: Optional[CompressionCommitFence]) -> None:
        self._fence, self._clock, self._stage = fence, BuildStageClock("compression_stages"), "admission"
        self._thread = threading.get_ident()  # its CPU clock; parallel summary calls run on others
        self._waits_lock, self._waits, self._around = threading.Lock(), 0, ""
        self._routes: list[dict[str, str]] = []  # ``route_info`` of the calls in flight
        if fence is not None:
            fence.stages = self

    def enter(self, stage: str, *, waits_for_model: bool = False) -> None:
        if threading.get_ident() == self._thread:
            self._clock.lap(self._stage)
        self._stage = stage
        if self._fence is not None:
            self._fence.touch_local_progress("" if waits_for_model else stage)

    @contextlib.contextmanager
    def waiting_for_model(self, route_info: dict[str, str] | None = None) -> Iterator[None]:
        """Until the last of several overlapping calls returns, the attempt waits for a model."""
        route = {} if route_info is None else route_info
        with self._waits_lock:
            self._routes.append(route)
            self._waits += 1
            if self._waits == 1:
                self._around = self._stage
                self.enter("summary model", waits_for_model=True)
        try:
            yield
        finally:
            with self._waits_lock:
                self._waits -= 1
                if self._fence is None or not self._fence.is_cancelled:  # the watchdog reads them after it cancels
                    self._routes = [asked for asked in self._routes if asked is not route]
                if not self._waits:
                    self.enter(self._around)

    def asked_routes(self) -> str:
        """``provider/model`` of each call in flight, or in flight when the attempt was cancelled."""
        with self._waits_lock:
            return ", ".join(sorted({f"{r['provider']}/{r.get('model', '')}" for r in self._routes if r.get("provider")}))

    def finish(self, session: object) -> None:
        self._clock.lap(self._stage)
        self._clock.finish(session, last=self._stage)


@contextlib.contextmanager
def compression_deadline_scope(fence: Optional[CompressionCommitFence]):
    """Share *fence*'s deadline with the summary stream, live, and push it back while the
    server reads the prompt. A stream checks the deadline as it reads, so a later summary
    call in the same attempt sees the extended deadline too."""
    from agent.auxiliary_client import aux_stream_deadline
    from agent.local_prompt_progress import prompt_reading_hook

    if fence is None:
        yield
        return
    token = _active_fence.set(fence)
    try:
        with (
            fence.clock.bind(), aux_stream_deadline(lambda: fence.deadline_monotonic),
            prompt_reading_hook(fence.extend_deadline),
        ):
            yield
    finally:
        _active_fence.reset(token)
