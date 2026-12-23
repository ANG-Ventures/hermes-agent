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
from typing import TYPE_CHECKING, Optional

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


def effective_ceiling(fence: CompressionCommitFence, ceiling: float, wait_started: float) -> float:
    """The total limit for a host that started waiting at *wait_started*: the configured
    *ceiling*, or longer once prompt reading pushed the fence deadline back."""
    deadline = fence.deadline_monotonic
    return ceiling if deadline is None else max(ceiling, deadline - wait_started)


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
    with aux_stream_deadline(lambda: fence.deadline_monotonic), prompt_reading_hook(fence.extend_deadline):
        yield
