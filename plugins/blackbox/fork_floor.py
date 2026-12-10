"""Fork route record + first-call cache floor (t_81c46ea5). Two WARNING tokens a daily job counts:
``blackbox.fork_route_mismatch`` (requested fork, got not fork: impossible since t_cbd87e59) and
``blackbox.fork_first_call_cold`` (one line per fork child whose first measured call missed a floor)."""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

ROUTE_MISMATCH_TOKEN = "blackbox.fork_route_mismatch"
COLD_TOKEN = "blackbox.fork_first_call_cold"
# Studio turns.db, all 372 measured forks (2026-12-09): correct forks leave 1,147 tokens uncached at
# p50, 2,317 at most (the parent's last answer + frame + brief); the 7 misses left 31,274 to 611,447.
# Not keyed on the parent's last call: a fork from a mid-turn parent is cut at its last COMPLETE turn.
UNCACHED_BOUND = 4000
SHARE_FLOOR = 0.80          # coarse second line, only for prompts of at least SHARE_MIN_PROMPT
SHARE_MIN_PROMPT = 10_000
COLD_PARENT_S = 55 * 60


def check_route_pair(requested: Any, got: Any, session_id: Any) -> None:
    if requested == "fork" and got != "fork":
        logger.warning("%s child=%s requested=fork got=%s", ROUTE_MISMATCH_TOKEN, session_id or "-", got or "-")


def first_call_fault(read: int, prompt: int) -> Optional[str]:
    """The floor a fork's first call missed (``uncached_bound`` | ``share``), or None."""
    if prompt - read > UNCACHED_BOUND:
        return "uncached_bound"
    if prompt >= SHARE_MIN_PROMPT and read < SHARE_FLOOR * prompt:
        return "share"
    return None


def cold_cause(parent: dict, ts: float, seat: Any, model: Any) -> str:
    if parent.get("ts") is not None and ts - parent["ts"] > COLD_PARENT_S:
        return "cold_parent_expected"
    if parent.get("seat") and seat and parent["seat"] != seat:
        return "seat_differs"
    if parent.get("model") and model and parent["model"] != model:
        return "model_differs"
    return "unexplained"


def observe_call(agent: Any, *, ts: float, seat: Any, model: Any, usage: Any) -> None:
    """Every main-lane call: keep it as the agent's last call (a later fork's parent facts); on a fork
    child's first measured call, write the cold line when a floor is missed. Never raises."""
    try:
        read = int(getattr(usage, "cache_read_tokens", 0) or 0)
        write = int(getattr(usage, "cache_write_tokens", 0) or 0)
        known = not any(getattr(usage, k, False) for k in
                        ("cache_read_tokens_unknown", "cache_write_tokens_unknown", "input_tokens_unknown"))
        prompt = int(getattr(usage, "input_tokens", 0) or 0) + read + write
        agent._blackbox_last_call = {"ts": ts, "seat": seat, "model": model}
        if (getattr(agent, "_inherit_route", None) != "fork" or getattr(agent, "_fork_first_call_seen", False)
                or not (known and prompt)):   # a usage-less call is not a reading; the next measured one is
            return
        agent._fork_first_call_seen = True
        parent = getattr(agent, "_fork_parent_last_call", None) or {}
        test = first_call_fault(read, prompt)
        if test is not None:
            logger.warning(
                "%s child=%s parent_session=%s parent_seat=%s child_seat=%s read=%d prompt=%d share=%.3f "
                "test=%s cause=%s", COLD_TOKEN, getattr(agent, "session_id", None) or "-",
                getattr(agent, "_fork_parent_session_id", None) or "-", parent.get("seat") or "-", seat or "-",
                read, prompt, read / prompt, test, cold_cause(parent, ts, seat, model))
    except Exception:
        logger.debug("blackbox fork floor observe failed", exc_info=True)
