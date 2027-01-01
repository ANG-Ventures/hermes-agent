"""Why a child's owner stopped waiting for it, and the limit on the time before its first model call."""
from __future__ import annotations

import logging
import sys
import time
from typing import Any, Optional

from agent.inactivity_watch import get_activity_summary
from agent.subagents.config import _knob, _parse_timeout

logger = logging.getLogger(__name__)

DEFAULT_FIRST_CALL_SECONDS = 600.0
# This checkout as its frames spell it: this file's own name, minus its place in the repo.
_ROOT = __file__[:-len("agent/subagents/hang.py")]


class ChildHung(TimeoutError):
    """The child made no progress event for delegation.hung_child_seconds."""

    status, phase = "timeout", "no_progress"

    def __init__(self, seconds: float) -> None:
        super().__init__(f"no progress for {seconds:g}s")
        self.seconds = seconds

    def notice(self, duration: float, step: str) -> str:
        return f"Timed out after {duration}s"

    def describe(self, api_calls: int, step: str) -> str:
        return (
            f"Subagent made no progress for {self.seconds:g}s (delegation.hung_child_seconds) with {api_calls} "
            "API call(s) completed — blocked inside one API call or one tool call (liveness heartbeats are not "
            "progress). It was stopped."
        )


class NoFirstCall(ChildHung):
    """The child started no model call within delegation.first_call_seconds."""

    status, phase = "error", "before_first_llm_call"

    def notice(self, duration: float, step: str) -> str:
        return f"Stopped after {duration}s without starting a model call. Last step: {step}"

    def describe(self, api_calls: int, step: str) -> str:
        return (
            f"Subagent started no model call in {self.seconds:g}s "
            f"(delegation.first_call_seconds). It was stopped. Last step reached: {step}."
        )


def first_call_seconds() -> Optional[float]:
    """``delegation.first_call_seconds``: 0 or negative disables; floored like the other child ceilings."""
    return _knob(
        "first_call_seconds", _parse_timeout, DEFAULT_FIRST_CALL_SECONDS,
        "delegation.first_call_seconds=%r is not a valid number; using the default",
    )


def started_no_call(child: Any) -> bool:
    """True only when the child itself reports that no model request has gone out."""
    return get_activity_summary(child).get("model_call_started") is False


def time_first_call(child: Any) -> None:
    """Log once how long after now, the submit of the child's turn, its first model request goes out."""
    submitted = time.monotonic()

    def _first() -> None:
        logger.info("delegate_task first_request: subagent=%s seconds=%.1f",
                    getattr(child, "_subagent_id", None), time.monotonic() - submitted)

    child._on_first_model_call = _first


def calls_made(child: Any, hung: Optional[ChildHung]) -> int:
    """The child's model calls; 0 for ``NoFirstCall``, whose counter may have moved before the request went out."""
    if isinstance(hung, NoFirstCall):
        return 0
    return int(get_activity_summary(child).get("api_call_count", 0) or 0)


def last_step(child: Any, worker: Any) -> str:
    """The child's last activity, and the innermost function of this repo its worker thread is in now.

    The activity alone is not enough: nearly every child stuck before its first call reads "starting new turn".
    Names only, no file access: on a dead mount that would hang the owner before it stops the child."""
    step = repr(get_activity_summary(child).get("last_activity_desc") or "unknown")
    frame = sys._current_frames().get(getattr(worker, "ident", None))
    while frame is not None:
        path = frame.f_code.co_filename
        if path.startswith(_ROOT) and "site-packages" not in path:
            return f"{step}, in {frame.f_code.co_name} ({path[len(_ROOT):]}:{frame.f_lineno})"
        frame = frame.f_back
    return step
