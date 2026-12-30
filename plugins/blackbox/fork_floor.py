"""Fork route record + first-call cache floor (t_81c46ea5). Two WARNING tokens a daily job counts:
``blackbox.fork_route_mismatch`` (requested fork, got not fork: impossible since t_cbd87e59) and
``blackbox.fork_first_call_cold`` (one line per fork child whose first SERVED call missed a floor or had unknown cache usage)."""

from __future__ import annotations

import logging
from typing import Any, Optional

from tools.delegate_tool_fork import fork_warm_bound_for

logger = logging.getLogger(__name__)

ROUTE_MISMATCH_TOKEN = "blackbox.fork_route_mismatch"
COLD_TOKEN = "blackbox.fork_first_call_cold"
UNSERVED_TOKEN = "blackbox.fork_call_unserved"   # INFO: an attempt that served no prompt tokens (refused, 503)
# Studio turns.db, all 372 measured forks (2026-12-09): correct forks leave 1,147 tokens uncached at
# p50, 2,317 at most (the parent's last answer + frame + brief); the 7 misses left 31,274 to 611,447.
# Not keyed on the parent's last call: a fork from a mid-turn parent is cut at its last COMPLETE turn.
UNCACHED_BOUND = 4000
SHARE_FLOOR = 0.80          # coarse second line, only for prompts of at least SHARE_MIN_PROMPT
SHARE_MIN_PROMPT = 10_000


def check_route_pair(requested: Any, got: Any, session_id: Any) -> None:
    if requested == "fork" and got not in ("fork", "refused"):   # refused: a bridge seed refusal (t_311416a3)
        logger.warning("%s child=%s requested=fork got=%s", ROUTE_MISMATCH_TOKEN, session_id or "-", got or "-")


def first_call_fault(read: int, prompt: int, cached: Optional[int] = None) -> Optional[str]:
    """The floor a fork's first call missed (``uncached_bound`` | ``share``), or None. ``cached``: what the parent's
    recorded call had cached. A child that read all of it missed nothing, however long the parent's last answer, the
    frame and the brief after it are (t_13861fa4: 10 of 36 "misses" on 12-29). None or 0 says nothing (OpenAI seats
    report no cache write): the floors alone decide."""
    if cached and read >= cached:
        return None
    if prompt - read > UNCACHED_BOUND:
        return "uncached_bound"
    if prompt >= SHARE_MIN_PROMPT and read < SHARE_FLOOR * prompt:
        return "share"
    return None


def cold_cause(parent: dict, ts: float, seat: Any, model: Any) -> str:
    if parent.get("ts") is not None and ts - parent["ts"] > fork_warm_bound_for(parent.get("provider"), model=parent.get("model")):
        return "cold_parent_expected"
    if parent.get("seat") and seat and parent["seat"] != seat:
        return "seat_differs"
    if parent.get("model") and model and parent["model"] != model:
        return "model_differs"
    return "unexplained"


def parent_facts(parent: Any, *, cut: bool, now: float) -> dict:
    """``turns.fork_parent_json``: the parent call the fork's prefix was cut at. ``cut`` (a mid-turn
    parent): the last call of its last FINISHED turn, else its latest call. ``call`` says which.
    A turn that has made no call yet (busy cut right after its user row) leaves the latest call
    on the finished turn, so that call is the one taken (Prism a1ac87e32448). Known limit (ruled
    by-design 2026-12-09): after an interrupted turn the record may name that turn's last call; the
    field is descriptive, the cold line's decision reads the child's own first call.
    Keys: call, provider, seat, model, ts, cached, warm_gap_s, warm_bound_s, warm."""
    in_turn = getattr(parent, "_blackbox_last_call_turn", None) == getattr(parent, "_current_turn_id", None)
    src = getattr(parent, "_blackbox_last_finished_call" if cut and in_turn else "_blackbox_last_call", None) or {}
    gap = round(now - src["ts"]) if src.get("ts") is not None else None
    provider = src.get("provider") or getattr(parent, "provider", None)
    bound = fork_warm_bound_for(provider, model=src.get("model") or getattr(parent, "model", None))
    return {"call": ("last_finished_turn" if cut else "latest") if src else "none",
            "provider": provider, "seat": src.get("seat"),
            "model": src.get("model"), "ts": src.get("ts"), "cached": src.get("cached"), "warm_gap_s": gap,
            "warm_bound_s": bound, "warm": None if gap is None else gap <= bound}


def observe_call(agent: Any, *, ts: float, provider: Any, seat: Any, model: Any, usage: Any,
                 api_mode: Any = None) -> None:
    """Every main-lane call: keep it as the agent's latest call, and the previous turn's last call as its
    last FINISHED call (a later fork's parent facts); on a fork child's first SERVED call (prompt > 0), write
    the cold line when a floor is missed, or ``test=unmeasured`` when its cache usage is unknown. An attempt
    that served no prompt (a refusal, a 503) is logged as ``fork_call_unserved`` and graded never. Never raises."""
    try:
        from agent.usage_pricing import CanonicalUsage, normalize_usage
        if not isinstance(usage, CanonicalUsage):
            usage = normalize_usage(usage, provider=provider, api_mode=api_mode)
        read = int(getattr(usage, "cache_read_tokens", 0) or 0)
        write = int(getattr(usage, "cache_write_tokens", 0) or 0)
        known = not any(getattr(usage, k, False) for k in
                        ("usage_unknown", "cache_read_tokens_unknown", "cache_write_tokens_unknown", "input_tokens_unknown"))
        prompt = int(getattr(usage, "input_tokens", 0) or 0) + read + write
        turn = getattr(agent, "_current_turn_id", None)
        new_turn = getattr(agent, "_blackbox_last_call_turn", None) != turn
        if new_turn and getattr(agent, "_blackbox_last_call", None):
            agent._blackbox_last_finished_call = agent._blackbox_last_call
        agent._blackbox_last_call_turn = turn
        agent._blackbox_last_call = {"ts": ts, "provider": provider, "seat": seat, "model": model,
                                     "cached": read + write if known and prompt else None}
        # This turn's first SERVED call also caches the cut prefix on its route (t_61eb98ce). A failed
        # attempt (usage None: no prompt) never takes it, so a fallback that serves the first round does.
        if new_turn:
            agent._blackbox_turn_first_call = None
        if known and prompt and not getattr(agent, "_blackbox_turn_first_call", None):
            agent._blackbox_turn_first_call = agent._blackbox_last_call
        if getattr(agent, "_inherit_route", None) != "fork" or getattr(agent, "_fork_first_call_seen", False):
            return
        if not prompt:   # a refused/failed attempt served no tokens: not the first call (t_90438b0f)
            logger.info("%s child=%s seat=%s", UNSERVED_TOKEN, getattr(agent, "session_id", None) or "-", seat or "-")
            return
        agent._fork_first_call_seen = True
        parent = getattr(agent, "_fork_parent", None) or {}
        test = first_call_fault(read, prompt, parent.get("cached")) if known else "unmeasured"
        if test is not None:
            logger.warning(
                "%s child=%s parent_session=%s parent_seat=%s child_seat=%s read=%d prompt=%d share=%s "
                "test=%s cause=%s", COLD_TOKEN, getattr(agent, "session_id", None) or "-",
                getattr(agent, "_fork_parent_session_id", None) or "-", parent.get("seat") or "-", seat or "-",
                read, prompt, f"{read / prompt:.3f}" if prompt else "-", test, cold_cause(parent, ts, seat, model))
    except Exception:
        logger.debug("blackbox fork floor observe failed", exc_info=True)
