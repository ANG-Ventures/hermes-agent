"""Boomerang v2 P2: ``inherit_mode="fork"`` (spec 2026-10-18 §5.1/§5.2, D-8/10/14/16/17/18; D-9 superseded).

A fork child's request prefix is byte-identical to the parent's (same system prompt,
tools[], thinking config, cache ttl, message array through the parent's last complete
assistant turn) so its first request, pinned to the parent's seat (P1), reads the
parent's warm cache. Anything that would make the prefix diverge is logged as
``boomerang.fork_ineligible reason=<...>`` (INV-2): a near-fork writes cold and still
claims a saving, so it is never shipped. There is no other inheritance route (t_cbd87e59,
owner ruling 2026-12-08): the summary fold is deleted. A requested fork is a real fork or a
refusal with one line, never a fresh child (owner, Discord 1580367785169526917): no child is
built and the caller gets :func:`refusal_line`. A brief-only child exists only when asked for by
name (delegate_task without inheritance).
"""
from __future__ import annotations

import contextvars
import copy
import json
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from agent.fallback_events import OUT_OF_CREDITS, pending_out_of_credits
from agent.fork_ext.relay_headers import credit_pin_url, fork_seat_lane, takes_fork_pin
from agent.fork_ext.seat_hint import inherit_seat_binding
from agent.lane_facts import pool_capabilities

logger = logging.getLogger("tools.delegate_tool")

# D-16: fork and branch are one mode. The only inheritance route (t_cbd87e59).
_MODE_ALIASES = {"fork": "fork", "branch": "fork"}
INHERIT_MODES = ("fork", "branch")
#: One line naming the replacement for any other value (the removed fold included).
MODE_REFUSAL = ("inherit_mode must be 'fork' (or 'branch'); the history-fold mode was removed (t_cbd87e59): "
                "use 'fork' to continue this conversation, or omit inherit_context and write the whole brief "
                "in goal/context")

_WARM_MARGIN_S = 300
_TTL_SECONDS = {"1h": 3600, "5m": 300}


def fork_warm_bound_s(ttl_s: int = _TTL_SECONDS["1h"]) -> int:
    """Seconds since the parent's last call within which it may fork: its cache lifetime minus
    ``_WARM_MARGIN_S``, the time left for the child's first call to reach the provider before the
    cache expires. Our limit, not the provider's. Default: the 1h tier the fleet asks for
    (agent/prompt_caching.py), 55 min. Read through fork_warm_bound_for (fork_eligible and the blackbox telemetry)."""
    return ttl_s - _WARM_MARGIN_S


# t_5dc686ba probe: openai-elr children read the parent's cache at 2/5/10/20 min idle (99%) and 0/14% at 40 min
# (the parent too): the org's prompt cache, not the relay's 1 h binding, is the limit. Past it: refused warm.
OPENAI_ELR_WARM_BOUND_S = 20 * 60
# t_48e7c7e7: kimi on cpa reads 66-100% of the prior prompt at 20.6-30.0 min idle, 0-17% at 30.2-63.1 min; the
# largest warm kimi fork was 29.3 min, one at 45 min read 0. gpt on cpa has no cliff and keeps 55 min.
CPA_KIMI_WARM_BOUND_S = 29 * 60


def fork_warm_bound_for(provider, ttl_s: int = _TTL_SECONDS["1h"], model=None) -> int:
    """The ONE warm bound per provider: fork_eligible enforces it, blackbox fork_floor records it."""
    p = str(provider or "").strip().lower()
    # Last path segment: cpa/kimi-k3.1-pro, the family alias kimi, membership ids k3 / k3-256k.
    if p == "cpa" and str(model or "").strip().lower().split("/")[-1].startswith(("kimi", "k3")):
        return CPA_KIMI_WARM_BOUND_S
    return OPENAI_ELR_WARM_BOUND_S if p == "openai-elr" else fork_warm_bound_s(ttl_s)

# Above any live registry generation, so a compaction-boundary tool refresh cannot
# rebuild the fork's tools[] and break the prefix (same rule as the review fork).
_FROZEN_TOOL_SNAPSHOT_GENERATION = 2_147_483_647


# Owner (Discord 1580367785169526917, hermes-skills#826): a refused fork is never swapped for a brief-only child.
_REPLACEMENT = ("drop the override to fork, or report this line; "
                "a brief-only child only when the person asked for one by name")
#: The same tail for a fork that a gateway restart cut and that could not start again (t_dd69a5c6).
_RELAUNCH_REPLACEMENT = ("a gateway restart cut this task and it is NOT running now: dispatch it again from this "
                         "session, and tell it that an earlier attempt may already have made live writes")
#: Why a requested fork cannot run, one entry per reason the builder can produce (contract-tested).
REFUSAL_REASONS = {
    "fork_depth": "a fork cannot fork again",
    "same_lane": "forks are not available on this lane yet",
    "bridge_fork_key": ("no per-child bridge fork key can be formed for this fork (claude-bpx reads "
                        "hermes-sess:<parent>-fork-<child id>, child id [A-Za-z0-9_.]{1,64}, 96 chars in all)"),
    "same_model": "a fork cannot change model",
    "cut_route_unservable": ("the parent's last finished turn was cached on another model or lane than the one "
                             "it runs on now (a fallback in the turn), so the fork cannot read that cache"),
    "seat_known": "the parent's seat is unknown, so the fork cannot read its cache",
    "credential": "the parent sends a different key than the one the fork would be built with",
    "warm": "the parent's cache is cold",
    "turn_complete": "the parent has no complete turn to fork from",
    "same_request_params": "the fork's request parameters would differ from the parent's",
    "explicit_child_route": "a fork cannot change model, provider or effort",
    "pin_refused": "the relay refused the parent's seat for the fork",
    "out_of_credits": "the parent's lane is out of credits (HTTP 402), so the fork's first call was not served",
    "bridge_seed_refused": ("the bridge cannot seed the fork from the parent's session, so it would run without "
                            "the parent's cache"),
}


def refusal_line(reason: str, lane: Any = None) -> str:
    """The one line a caller gets for a refused fork: why, then what to call instead. With ``lane``, a
    ``[lane=<provider> reason=<token>]`` tail a pager keys on without parsing the prose (t_ffb9bf3e)."""
    token = str(reason).split(":", 1)[0]
    why = REFUSAL_REASONS.get(token, f"the fork cannot run ({reason})")
    tail = f" [lane={_lane_of(lane)} reason={token}]" if lane is not None else ""
    return f"fork refused: {why}; {_replacement(lane)}{tail}"


def _replacement(agent: Any) -> str:
    """What the caller does about a refusal; *agent* is the refused fork or the parent it was asked of."""
    return _RELAUNCH_REPLACEMENT if isinstance(getattr(agent, "_fork_attempt_note", None), str) else _REPLACEMENT


def _lane_of(agent_or_name: Any) -> str:
    name = agent_or_name if isinstance(agent_or_name, str) else getattr(agent_or_name, "provider", None)
    return (str(name or "").strip().lower() or "-").replace(" ", "_")


class ForkRefused(ValueError):
    """A requested fork cannot run: no child is built (never a fold, never a fresh child)."""

    def __init__(self, reason: str, lane: Any = None):
        super().__init__(refusal_line(reason, lane))
        self.reason = reason


_PIN_CAUSES = {"quota_model": "the parent's seat is out of quota for this model",
               "quota_seat": "the parent's seat is out of quota"}
#: claude-elr x-pool-credit values on a 503 that mean the pinned key cannot serve (orchestrator ruling
#: 2026-12-10 01:32). no_key is retried: it is both a 30 s 429 cooldown and a benched key, and the relay
#: does not say which; the pin is the URL path, so a retry reaches the parent's key or the same 503.
_ELR_CANNOT_SERVE = frozenset({"off", "exhausted", "auth"})


class ForkPinRefused(RuntimeError):
    """The fork's first call could not be served on the parent's seat; no other seat or model gets
    the fork prefix (t_855481e7). ``reason`` is ``pin_refused:<cause>`` for the fork_ineligible line."""

    def __init__(self, cause: str, *, unserved: bool = False, lane: Any = None):
        why = _PIN_CAUSES.get(cause, cause)
        what = ("the fork's first call failed on the parent's lane and a fork never falls back to another model"
                if unserved else REFUSAL_REASONS["pin_refused"])
        tail = f" [lane={_lane_of(lane)} reason=pin_refused]" if lane is not None else ""
        super().__init__(f"fork refused: {what} ({why}); {_replacement(lane)}{tail}")
        self.reason = f"pin_refused:{cause}"


class ForkSeedRefused(ForkPinRefused):
    """t_311416a3: the bridge answered the fork's first call 409 ``error.code=fork_seed_refused`` (claude-bpx#611):
    it cannot seed the child from the parent, so the fork would run cold. Our fixed reason; the bridge's
    ``error.reason`` text is never copied. A ForkPinRefused so every existing catch ends the child the same way."""

    def __init__(self, lane: Any = None):
        RuntimeError.__init__(self, refusal_line("bridge_seed_refused", lane))
        self.reason = "bridge_seed_refused"


class ForkOutOfCredits(ForkPinRefused):
    """t_60632505: the fork's first call got an HTTP 402. The lane can fork and no seat refused; its account has no
    credit. A ForkPinRefused so every existing catch ends the child the same way."""

    def __init__(self, lane: Any = None):
        RuntimeError.__init__(self, refusal_line(OUT_OF_CREDITS, lane))
        self.reason = OUT_OF_CREDITS


def _is_bridge_seed_refusal(agent: Any, error: Any) -> bool:
    """A fork child's unserved first call answered 409 with ``error.code`` ``fork_seed_refused`` (code only)."""
    if (getattr(agent, "_inherit_mode", None) != "fork" or getattr(agent, "_fork_pin_armed", False) is not True
            or getattr(agent, "_fork_first_served", False) or getattr(error, "status_code", None) != 409):
        return False
    body = getattr(error, "body", None)   # the response JSON, or the SDK's unwrapped ``error`` object
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    code = body.get("code") if isinstance(body, dict) else None   # ``code`` only: no alias, no JSON in a message
    return isinstance(code, str) and code.strip().lower() == "fork_seed_refused"


def mark_fork_seed_refused(agent: Any, error: Any) -> bool:
    """Route record of a seed refusal: requested fork, got ``refused``. Set where the failed attempt is
    recorded (``_record_failed_api_call``, before blackbox's cold-first-call check reads the route), so
    neither the cold line nor the route-mismatch line counts a refused fork."""
    if _is_bridge_seed_refusal(agent, error):
        agent._inherit_route = "refused"
        return True
    return False


def raise_if_fork_seed_refused(agent: Any, error: Any) -> None:
    """First thing ``handle_api_error`` does with a call's error, before any recovery reads its text (an
    image or unicode heuristic could resend), classification, retry or fallback: one refusal, no resend."""
    if mark_fork_seed_refused(agent, error):
        raise ForkSeedRefused(lane=agent)


FORK_PIN_RETRY_TOKEN = "boomerang.fork_pin_retry"


def retry_fork_on_next_seat(agent: Any, cause: Any) -> bool:
    """t_26b73d1e: the parent's seat is out of quota (``quota_model``/``quota_seat``) on a POOLED affinity
    lane: its cache there is unusable anyway, so re-send the fork's first call ONCE, unpinned, under the
    PARENT's ``x-hermes-session``: the pool serves it on the seat it would serve the parent's next request
    (and the parent's next request reads the prefix the fork writes there). Same model and lane; a second
    refusal or any other cause ends the fork as before. Returns True when the retry is armed."""
    parent_sid = getattr(agent, "_fork_parent_session_id", None)
    if (cause not in _PIN_CAUSES or getattr(agent, "_fork_pin_retried", False)
            or "session_affinity" not in pool_capabilities(getattr(agent, "provider", ""))
            or not isinstance(parent_sid, str) or not parent_sid):
        return False
    agent._fork_pin_retried = cause   # truthy: the one retry is spent; its failure refuses with this cause
    seat = (getattr(agent, "_first_request_extra_headers", None) or {}).get("x-hermes-pin-sub")
    agent._first_request_extra_headers = {"x-hermes-session": parent_sid}   # no pin: the pool picks the seat
    logger.info("%s cause=%s refused_seat=%s parent_session=%s child_session=%s lane=%s", FORK_PIN_RETRY_TOKEN,
                cause, seat or "-", parent_sid.replace(" ", "_"),
                str(getattr(agent, "session_id", "") or "-").replace(" ", "_"), _lane_of(agent))
    return True


def raise_if_fork_pin_refused(agent: Any, error: Any) -> bool:
    """A 503 the relay states as a refusal of the pinned seat (``x-pool-pin-refused``, error class
    ``quota_seat``/``quota_model``, or ``pinned sub unavailable:`` text) ends the fork, no fallback.
    Returns True instead when a quota refusal on a pooled lane armed the one retry on the pool's next
    seat (:func:`retry_fork_on_next_seat`): the caller re-sends the call at once."""
    if isinstance(error, ForkPinRefused):
        raise error  # a refusal raised inside the call path (an invalid 200's fallback step) is not retried
    retried = getattr(agent, "_fork_pin_retried", False)
    if (retried and getattr(agent, "_inherit_mode", None) == "fork" and getattr(agent, "_fork_pin_armed", False)
            and not getattr(agent, "_fork_first_served", False)):
        # The one next-seat retry failed (any error): refuse now, before generic backoff or fallback re-sends the prefix.
        raise ForkPinRefused(retried if isinstance(retried, str) else "pinned", lane=agent)
    if (getattr(agent, "_inherit_mode", None) != "fork" or not getattr(agent, "_fork_pin_armed", False)
            or not getattr(agent, "_fork_pin_sent", False)):   # sent = this attempt carried the first-call pin
        return False
    elr = fork_seat_lane(getattr(agent, "provider", None)) == "elr"
    if (not takes_fork_pin(getattr(agent, "provider", None)) and not elr) \
            or getattr(error, "status_code", None) != 503:
        return False
    from agent.error_classifier import pin_refusal_reason
    from agent.fallback_events import relay_error_class
    headers = getattr(getattr(error, "response", None), "headers", {}) or {}
    if elr:   # the credit relay's 503 on the /pin face: refuse only where x-pool-credit says the key cannot serve
        credit = str(headers.get("x-pool-credit") or "").strip().lower()
        if credit in _ELR_CANNOT_SERVE:
            raise ForkPinRefused(credit, lane=agent)
        return False   # rate_limited, egress_down, no_key (cooldown or benched: the relay cannot say), none: retry pinned
    stated = relay_error_class(error)[0]
    cause = headers.get("x-pool-pin-refused") or (stated if stated in _PIN_CAUSES else None)
    if cause is None:
        cause = pin_refusal_reason(getattr(error, "body", None))
        cause = pin_refusal_reason(str(error)) if cause is None else cause
    if cause is not None:
        if retry_fork_on_next_seat(agent, cause):
            return True
        raise ForkPinRefused(cause or "pinned", lane=agent)
    return False


def raise_if_fork_unserved(agent: Any, reason: Any = None) -> None:
    """Called before any fallback step: a fork child whose first call is unserved never sends its prefix to
    another model, whatever the parent's lane (one path for a pooled Claude seat, a GPT seat, any lane).
    With no fallback left the step is a no-op today, so the same retries run on and nothing changes."""
    has_chain = getattr(agent, "_has_pending_fallback", None)
    if (getattr(agent, "_inherit_mode", None) == "fork" and getattr(agent, "_fork_pin_armed", False) is True
            and not getattr(agent, "_fork_first_served", False) and (not callable(has_chain) or has_chain())):
        if pending_out_of_credits(agent, reason):
            raise ForkOutOfCredits(lane=agent)
        raise ForkPinRefused(str(getattr(reason, "value", reason) or "retries_spent"), unserved=True, lane=agent)


def normalize_inherit_mode(value: Any) -> Optional[str]:
    """``"fork"|"branch"`` -> ``"fork"``, None/"" -> None.

    Raises ValueError (:data:`MODE_REFUSAL`) on anything else, the removed fold mode included."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    mode = _MODE_ALIASES.get(str(value).strip().lower())
    if mode is None:
        raise ValueError(f"{MODE_REFUSAL}; got {value!r}")
    return mode


def resolve_inherit_mode(inherit_context: Any, inherit_mode: Any) -> Optional[str]:
    """Effective mode for one task: None = no inheritance (INV-1), else ``"fork"``.

    ``inherit_context=true`` with no mode is a fork (t_cbd87e59); an explicit mode implies inheritance."""
    mode = normalize_inherit_mode(inherit_mode)
    if mode is not None:
        return mode
    return "fork" if inherit_context else None


#: The key a recorded task keeps its dispatch refusal under: the caller was told, so no relaunch may run it.
DISPATCH_REFUSAL = "dispatch_refusal"


def is_fork_task(task: Any) -> bool:
    """A recorded task that was dispatched as a fork; one its dispatch refused is not started again."""
    return (isinstance(task, dict) and bool(task.get("inherit_context") or task.get("inherit_mode"))
            and not task.get(DISPATCH_REFUSAL))


#: Where an agent keeps the children its interrupt() reaches, and a stop it already got.
_STOP_FIELDS = ("_active_children", "_active_children_lock", "_interrupt_requested", "_interrupt_message",
                "_hard_interrupt_requested", "_tool_interrupt_reason")


def recovered_fork_parent(parent: Any, task: Dict[str, Any], record: Dict[str, Any], transcript: Any,
                          rebuild: Any) -> Any:
    """The parent a recorded *task* is built from: for a fork the live parent the relaunch waited for
    (``gateway/fork_relaunch.py``), else ``rebuild()``, the one made from the record. A fork's parent carries the
    attempt note its child's frame says and its refusal reads."""
    live = getattr(parent, "_live_fork_parent", None) if is_fork_task(task) else None
    chosen = rebuild() if live is None else copy.copy(live)
    if live is not None:
        # The fork belongs to its unit: a stop of the unit reaches it, a stop of the session's turn does not.
        vars(chosen).update({name: vars(parent)[name] for name in _STOP_FIELDS if name in vars(parent)})
        chosen._delegate_children_log = []
    attempt = record.get("attempt") or {}
    if is_fork_task(task) and int(attempt.get("generation") or 0) > 0:
        chosen._fork_attempt_note = attempt_note(int(attempt.get("redispatch_count") or 1) + 1, transcript)
    return chosen


def attempt_note(attempt: int, transcript: Any) -> str:
    """What a relaunched fork is told about the run the restart cut. Nothing that run did is undone."""
    read = (f"Its transcript is {transcript}, ending at the last 'final' line; a tool line with no result after it "
            "may or may not have taken effect. Read it first. ") if transcript else ""
    return (f"THIS IS ATTEMPT {attempt} OF THIS TASK. A gateway restart cut the attempt before it, possibly in the "
            "middle of a tool call. Whatever it already did stands: files, commits, pushes, messages, cards, deploys. "
            f"{read}Check the real state of every write before you make it again, then go on from there.")


def parent_cache_ttl_seconds(parent: Any) -> int:
    """TTL of the parent's warm prefix, from its LAST cache-writing response (P0.4).

    apx bills 1h unless the seat is in overage, whatever the request asked for, so the
    usage split is the truth; ``_cache_ttl`` is only the fallback when no split was seen."""
    split = getattr(parent, "_last_cache_creation_split", None)
    if isinstance(split, dict):
        if (split.get("1h") or 0) > 0:
            return 3600
        if (split.get("5m") or 0) > 0:
            return 300
    return _TTL_SECONDS.get(str(getattr(parent, "_cache_ttl", "") or "").strip().lower(), 300)


def fork_prefix_messages(history: Any) -> Optional[List[Dict[str, Any]]]:
    """The parent transcript through its last COMPLETE assistant turn (D-8), or None.

    Complete = an assistant row with no tool calls (a final answer). Anything after it
    (the in-flight user turn of a delegate_task issued from the parent's own tool call,
    or an unfinished tool round) is dropped: that is exactly the prefix the parent's
    cache already holds."""
    if not isinstance(history, list):
        return None
    for idx in range(len(history) - 1, -1, -1):
        msg = history[idx]
        # finish_reason "incomplete" is an interim row of a continuation in flight (turn_final_response),
        # not a completed turn: the cut goes before it and its user message (t_8e5ac5a5 r2, F54 #4).
        if (isinstance(msg, dict) and msg.get("role") == "assistant" and not msg.get("tool_calls")
                and msg.get("finish_reason") != "incomplete"):
            return history[: idx + 1]
    return None


def _has_orphan_tool_calls(messages: List[Dict[str, Any]]) -> bool:
    answered = {m.get("tool_call_id") for m in messages if isinstance(m, dict) and m.get("role") == "tool"}
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            for tc in msg.get("tool_calls") or []:
                tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
                if tc_id and tc_id not in answered:
                    return True
    return False


def closed_round_prefix(messages: list[dict[str, Any]]) -> Optional[list[dict[str, Any]]]:
    """A new list of the same rows through the last tool result that leaves no call unanswered, or None."""
    for idx in range(len(messages) - 1, -1, -1):
        if messages[idx].get("role") == "tool" and not _has_orphan_tool_calls(messages[: idx + 1]):
            return messages[: idx + 1]
    return None


#: Marks the fork cut on the request copy of its row, between build_api_messages and the cache plan.
FORK_CUT_KEY = "_fork_cut_row"


def _last_served(parent: Any) -> float:
    on = getattr(parent, "last_served_on", None)   # OpenAI-seat and direct lanes stamp this one
    return max(getattr(parent, "last_served_at", None) or 0.0, on[1] if isinstance(on, tuple) else 0.0)


def served_since_compaction(parent: Any) -> bool:
    """A main-turn call was served after the first request that followed the last compaction was prepared."""
    return _last_served(parent) >= getattr(parent, "_fork_compacted_at", 0.0)


def _seat_can_move(parent: Any) -> bool:
    """The pool may serve *parent*'s next call on another seat. The credit relay takes a fork's pin in the URL, not in a
    header; a parent whose own URL is already pinned stays on its key (``credit_pin_url`` is None for it)."""
    return takes_fork_pin(parent.provider) or (fork_seat_lane(parent.provider) == "elr" and bool(
        credit_pin_url(parent.base_url, parent.last_served_by)))


def _fork_cut_index(parent: Any, rows: list[dict[str, Any]], finished: int) -> int:
    """The index in the request's *rows* of the last row a fork would inherit (:func:`fork_cut`), or -1."""
    prefix = fork_prefix_messages(rows[:finished])
    if prefix:
        return len(prefix) - 1
    compacted, turns = parent._fork_compacted_prefix, parent._fork_turn_prefix or ()
    # No turn anchor: a fork reads the whole list, so any finished answer in it is the cut, not the compacted rows.
    if not compacted or (not finished and fork_prefix_messages(rows)):
        return -1
    # Replay clean-up can drop rows before the turn's user row (rows[finished]); every row after it is one to one.
    cut = len(compacted) - 1 + finished - len(turns)
    same = 0 <= cut < len(rows) and rows[cut].get("tool_call_id") == compacted[-1].get("tool_call_id")
    return cut if same else -1


def mark_fork_cut(parent: Any, rows: list[dict[str, Any]], finished: int) -> list[dict[str, Any]]:
    """The *rows* of the request being built, a copy of the one a fork would be cut at (the last answer among the first
    *finished*, else the compacted cut) carrying :data:`FORK_CUT_KEY` when the request must put a cache breakpoint
    there. t_444f25a0: a cache entry exists only where a breakpoint
    was sent. A turn's first request marks the last answer, the later ones only their own newest rows, so a request that
    writes the whole prompt cold inside a turn left the cut uncached and every fork of that turn read nothing. Two
    things cause one: a compaction rewrites the rows, and a pool moves the conversation to another seat (t_fd6a681f,
    17 of 36 misses on 12-29). The move is known only from the answer, so a pooled lane marks the cut every time.
    A lane that never records a serve has no forks and keeps its usual breakpoints."""
    if not _last_served(parent) or (served_since_compaction(parent) and not _seat_can_move(parent)):
        return rows
    cut = _fork_cut_index(parent, rows, finished)
    return rows if cut < 0 else [*rows[:cut], {**rows[cut], FORK_CUT_KEY: True}, *rows[cut + 1:]]


def take_fork_cut(api_messages: list[dict[str, Any]]) -> Optional[int]:
    """Pop :data:`FORK_CUT_KEY` from the request rows; the index of the row that carried it, or None."""
    found = None
    for idx, row in enumerate(api_messages):
        if row.pop(FORK_CUT_KEY, None):
            found = idx
    return found


def cut_is_cached(view: Any, prompt: Any) -> bool:
    """Whether a cache can hold the rows of *view*, a snapshot of the busy parent. *prompt* is the parent's
    ``_fork_turn_prompt`` read BEFORE those rows: the system prompt of its last request. A compaction rebuilds the
    prompt first, the next request captures the new rows, and only its answer means they are cached (t_444f25a0). A
    cut in between reads nothing, also in a turn's opening compaction, where no row is captured yet and the view holds
    the last turn's rows (t_13861fa4)."""
    return (not view._fork_compaction_pending and served_since_compaction(view)
            and prompt in (None, view._cached_system_prompt))


def fork_cut(parent: Any, history: Any) -> tuple[Optional[list[dict[str, Any]]], bool]:
    """``(prefix, compacted)``: the rows a fork of *parent* inherits. ``history`` is the caller's ONE read of
    ``_parent_history`` (the finalizer may clear the capture). Its last finished turn when there is one; else,
    mid-turn after a compaction that left none, the compacted rows (t_cba09fbc), once a call was served
    after their capture: before that no cache holds them and the fork would write the whole context cold."""
    prefix = fork_prefix_messages(history)
    if prefix:
        return prefix, False
    compacted = getattr(parent, "_fork_compacted_prefix", None)
    if isinstance(compacted, list) and compacted and served_since_compaction(parent):
        return compacted, True
    return None, False


def _parent_history(parent: Any) -> Any:
    # t_e2e44436: mid-turn, the finished-turn rows the parent's own request is built from (by identity).
    turns = getattr(parent, "_fork_turn_prefix", None)
    if isinstance(turns, list):
        return turns
    history = getattr(parent, "_session_messages", None)
    return getattr(parent, "conversation_history", None) if history is None else history


def fork_seat_unrecorded(parent: Any) -> bool:
    """*parent* is on a lane whose fork names the parent's seat, and holds none that lane accepts: it was built
    since its last answer there (a gateway boot, an evicted agent) or no response named one. An OpenAI-seat or
    direct lane reports no seat; its account is the session id / key. A lane with no forks needs none either."""
    from agent.fork_ext.relay_headers import (
        OPENAI_SEAT_PROVIDERS, _on_affinity_relay, _on_lane_relay, _provider_of, direct_api_lane, fork_lane_seat_ok,
        fork_seat_lane,
    )

    provider = _provider_of(parent)
    if provider in OPENAI_SEAT_PROVIDERS or direct_api_lane(parent):
        return False
    names_a_seat = bool(fork_seat_lane(provider)) or _on_affinity_relay(parent) or _on_lane_relay(parent)
    return names_a_seat and not fork_lane_seat_ok(provider, getattr(parent, "last_served_by", None))


def fork_eligible(
    parent: Any, rt: Dict[str, Any], delegation_cfg: Any, *, now: Optional[float] = None,
) -> Tuple[bool, str]:
    """Pre-construction eligibility (spec §5.1). Returns ``(ok, reason)``; every predicate
    has its own reason. ``same_request_params`` is checked after construction
    (``request_fingerprint``) because only the built child carries the wire attributes."""
    from types import SimpleNamespace

    from agent.fork_ext.relay_headers import (
        OPENAI_SEAT_AFFINITY_TTL_S, OPENAI_SEAT_PROVIDERS, _active_origin, _on_affinity_relay, _on_lane_relay,
        credit_pin_url, direct_api_lane, direct_lane_cache_class, direct_warm_bound_s, fork_seat_lane,
    )

    # D-17: a fork (any delegated child) may not fork again; it holds the parent's full schema.
    if (getattr(parent, "_delegate_depth", 0) or 0) > 0 or getattr(parent, "side_agent", False) is True:
        return False, "fork_depth"
    provider = (getattr(parent, "provider", "") or "").strip().lower()
    # t_f53b9671: lane membership is the relay ORIGIN, the same predicate as the relay headers (t_f2d7a918):
    # a pinned face (claude-alx-N, claude-alxf-N) dials its pooled relay with a standing seat pin, so its
    # fork runs on the parent's own seat and model. Parent and child must dial the SAME relay origin;
    # a missing or unparsable base_url on either side fails closed, pooled names included.
    rt_view = SimpleNamespace(provider=rt.get("provider"), base_url=rt.get("base_url"), api_mode=rt.get("api_mode"),
                              requested_provider=rt.get("requested_provider"), acp_command=rt.get("acp_command"))
    # t_c503c92a: a direct API key lane has no seat: same lane, endpoint, credential and model is the lane test.
    direct = direct_api_lane(parent)
    if direct:
        if not _same_direct_lane(parent, rt, rt_view, direct):
            return False, "same_lane"
        # A query moved into the client's default_query (agent_init) is not carried to the child: refuse.
        if (getattr(parent, "_client_kwargs", None) or {}).get("default_query") or any(
                getattr(c, "default_query", None) for c in (getattr(parent, "client", None),
                                                            getattr(parent, "_anthropic_client", None))
                if c is not None and not callable(getattr(c, "default_query", None))):
            return False, "same_lane"
        # Messages requests send _anthropic_api_key; a parent refresh can move it off the compared api_key.
        if (getattr(parent, "api_mode", None) == "anthropic_messages"
                and getattr(parent, "_anthropic_api_key", None) != getattr(parent, "api_key", None)):
            return False, "credential"
    else:
        origin = _active_origin(parent)
        if (rt.get("provider") or "").strip().lower() != provider or not origin or origin != _active_origin(rt_view):
            return False, "same_lane"
    # t_99d7ac4a: an OpenAI-seat lane binds the child to the parent's account by the parent's session id
    # (apply_fork_overlay), not by a relay seat pin: same provider + same origin is the whole lane test.
    openai_seat = provider in OPENAI_SEAT_PROVIDERS
    # t_ffb9bf3e: claude-apx-N and claude-elr fork by their lane's own seat rule (fork_seat_lane).
    # t_39f96e9c: the dlr relay and the bpr tui face fork through the bridge's per-child key (claude-bpx#609).
    if not (direct or openai_seat or fork_seat_lane(provider)
            or (_on_affinity_relay(parent) and _on_affinity_relay(rt_view))
            or (_on_lane_relay(parent) and _on_lane_relay(rt_view))):
        return False, "same_lane"
    # An assertion, not a choice: build_fork_runtime forced the parent's model.
    if rt.get("model") != getattr(parent, "model", None):
        return False, "same_model"
    if not _cut_route_servable(parent, provider, now):
        return False, "cut_route_unservable"
    if fork_seat_unrecorded(parent) or (fork_seat_lane(provider) == "elr" and not credit_pin_url(
            getattr(parent, "base_url", None), getattr(parent, "last_served_by", None))):
        return False, "seat_known"
    served_at = getattr(parent, "last_served_at", None)
    if openai_seat or direct:   # warm only if the parent's last served call was on THIS provider (F91 low)
        on = getattr(parent, "last_served_on", None)   # direct: (provider, at, model); the model must be the current one
        served_at = on[1] if isinstance(on, tuple) and len(on) == (3 if direct else 2) and on[0] == provider and (
            not direct or on[2] == getattr(parent, "model", None)) else None
    # warm: now - last_served_at < ttl - 300. A 5m parent gets a negative window and NEVER
    # forks. INTENTIONAL (spec pass-2 RC-2): forks are for human-paced 1h sessions;
    # a machine-paced 5m source's fork is refused. Do not "fix" the margin.
    now = time.time() if now is None else now
    if direct:
        # Owner rule: a lane with a prompt cache is never forked cold. Any lane without a measured "none" row: the
        # parent's last call on it, on this model, must be inside the bound. Measured no cache: nothing to miss.
        if direct_lane_cache_class(parent, provider) != "none" and (
                not isinstance(served_at, (int, float)) or now - served_at >= direct_warm_bound_s(parent)):
            return False, "warm"
    else:
        ttl_s = OPENAI_SEAT_AFFINITY_TTL_S if openai_seat else parent_cache_ttl_seconds(parent)
        if not isinstance(served_at, (int, float)) or now - served_at >= fork_warm_bound_for(provider, ttl_s, getattr(parent, "model", None)):
            return False, "warm"
    prefix, _ = fork_cut(parent, _parent_history(parent))
    if not prefix or _has_orphan_tool_calls(prefix):
        return False, "turn_complete"
    if not isinstance(getattr(parent, "_cached_system_prompt", None), str):
        return False, "same_request_params"
    # No prefix-size ceiling (Ace 2026-10-21, supersedes D-9): a fork child over the
    # compaction threshold compacts through the same turn-loop path the parent uses.
    return True, ""


def _same_direct_lane(parent: Any, rt: Dict[str, Any], rt_view: Any, lane: str) -> bool:
    """t_c503c92a: the child resolves the parent's direct lane: same lane name and provider, the same endpoint
    (scheme, host, port, path; one trailing ``/`` ignored), wire and credential. A credential that is not a plain
    key on both sides (a minted token, none) cannot be compared, so it fails closed."""
    import hmac

    from agent.fork_ext.relay_headers import _active_url, direct_api_lane

    if (direct_api_lane(rt_view) != lane or (rt.get("provider") or "").strip().lower() != _lane_of(parent)
            or rt.get("api_mode") != getattr(parent, "api_mode", None)):
        return False
    ours, theirs = _active_url(parent), _active_url(rt_view)
    if not ours or _endpoint_key(ours) != _endpoint_key(theirs):
        return False
    pkey, ckey = getattr(parent, "api_key", None), rt.get("api_key")
    return (isinstance(pkey, str) and isinstance(ckey, str) and bool(pkey.strip())
            and hmac.compare_digest(pkey.encode(), ckey.encode()))


def _cut_route_servable(parent: Any, provider: str, now: Optional[float]) -> bool:
    """t_61eb98ce: the fork's prefix is cached under the call blackbox records as the cut's
    (``parent_facts``: a cut fork's last finished turn, else the latest call), and under the first call
    of the turn in flight, which sent the same rows. The child runs on the parent's CURRENT model and
    lane; after a fallback INSIDE the turn neither call ran there and the child would write cold. False
    then: refused, never run on another model or lane. No record: nothing compared, main decides."""
    try:
        from plugins.blackbox.fork_floor import parent_facts
        from agent.subagents.child_run import DETACHED_FROM_PARENT_TURN
        cut = (isinstance(getattr(parent, "_fork_turn_prefix", None), list)
               or getattr(parent, "_fork_turn_in_flight", False) is True or DETACHED_FROM_PARENT_TURN.get() is not parent)
        calls = [parent_facts(parent, cut=cut, now=time.time() if now is None else now)]
    except Exception:
        logger.debug("fork cut route record unreadable", exc_info=True)
        return True
    if calls[0].get("call") in (None, "none"):
        return True
    if cut and getattr(parent, "_blackbox_last_call_turn", None) == getattr(parent, "_current_turn_id", None):
        calls.append(getattr(parent, "_blackbox_turn_first_call", None) or {})
    # Not the seat: a pooled seat that moved under the same model and lane already holds the prefix
    # (Studio 7 d: 4 of 4 such forks read warm); the child keeps main's pin on the current seat.
    return any((not c.get("model") or c["model"] == getattr(parent, "model", None))
               and (not c.get("provider") or str(c["provider"]).strip().lower() == provider) for c in calls if c)


def build_fork_runtime(rt: Dict[str, Any], parent: Any) -> Dict[str, Any]:
    """Force the child runtime to the PARENT's lane/model/thinking config (spec RC-1),
    ignoring delegation.model/provider/reasoning_effort: anything else rewrites bytes."""
    forced = dict(rt)
    forced["model"] = getattr(parent, "model", None)
    from agent.fork_ext.relay_headers import credit_face_url, credit_pin_url, fork_seat_lane

    if fork_seat_lane(getattr(parent, "provider", None)) == "elr":   # hard pin to the parent's key (t_ffb9bf3e)
        # Read any pin the runtime already carries back as the face first: the child dials the PARENT's key.
        face = credit_face_url(forced.get("base_url"))
        forced["base_url"] = credit_pin_url(face, getattr(parent, "last_served_by", None)) or face
    from agent.persistent_reasoning import strip_for_child

    forced["reasoning_config"] = copy.deepcopy(strip_for_child(getattr(parent, "reasoning_config", None)))
    if isinstance(getattr(parent, "max_tokens", None), int):
        forced["max_tokens"] = parent.max_tokens
    return forced


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))


def _endpoint_key(base_url: Any) -> Any:
    """*base_url* with one trailing ``/`` stripped from its PATH only; anything unparsable as written."""
    if not isinstance(base_url, str) or not base_url:
        return base_url
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(base_url)
    except ValueError:
        return base_url
    path = parts.path[:-1] if parts.path.endswith("/") else parts.path
    userinfo, at, hostport = parts.netloc.rpartition("@")
    host = parts.hostname or ""
    if host.endswith(".") and hostport.lower().startswith(host):   # the root dot names the same host (t_c503c92a)
        parts = parts._replace(netloc=userinfo + at + hostport[:len(host) - 1] + hostport[len(host):])
    return urlunsplit(parts._replace(path=path))


def durable_route_url(rt: Dict[str, Any], mode: Any) -> Any:
    """The URL a child's durable route keeps: an elr fork's credit pin is read back as the relay face."""
    from agent.fork_ext.relay_headers import fork_seat_lane

    if mode == "fork" and fork_seat_lane(rt.get("provider")) == "elr":
        return _credit_face_url(rt.get("base_url"))
    return rt.get("base_url")


def _credit_face_url(base_url: Any) -> Any:
    from agent.fork_ext.relay_headers import credit_face_url

    return credit_face_url(base_url)


def request_fingerprint(agent: Any) -> Dict[str, str]:
    """Every agent attribute that lands in the cached request prefix (spec §5.1
    ``same_request_params``). Compared parent vs child after construction."""
    from agent.fast_mode import effective_request_overrides

    fields = {
        "model": getattr(agent, "model", None),
        "provider": getattr(agent, "provider", None),
        # A trailing slash on the PATH is the same endpoint (an activated fallback stores ``.../v1/``, its
        # chain entry ``.../v1``); query and fragment are compared as written (t_8e5ac5a5 r2, F54 #6).
        "base_url": _endpoint_key(_credit_face_url(getattr(agent, "base_url", None))),
        "api_mode": getattr(agent, "api_mode", None),
        "reasoning_config": getattr(agent, "reasoning_config", None),
        "request_overrides": effective_request_overrides(agent),
        "cache_ttl": getattr(agent, "_cache_ttl", None),
        "prompt_caching": getattr(agent, "_use_prompt_caching", None),
        "native_cache_layout": getattr(agent, "_use_native_cache_layout", None),
        "max_tokens": getattr(agent, "max_tokens", None),
        "tools": getattr(agent, "tools", None) or [],
        "system_prompt": getattr(agent, "_cached_system_prompt", None),
        "system_static": getattr(agent, "_cached_system_prompt_static", None),
        "ephemeral_system_prompt": getattr(agent, "ephemeral_system_prompt", None),
        "prefill": getattr(agent, "prefill_messages", None) or [],
    }
    return {k: _json(v) for k, v in fields.items()}


def fork_constructor_overrides(parent: Any) -> Dict[str, Any]:
    """AIAgent kwargs a fork child is built with instead of the slim child prompt build."""
    return {
        "ephemeral_system_prompt": getattr(parent, "ephemeral_system_prompt", None),
        "prefill_messages": copy.deepcopy(getattr(parent, "prefill_messages", None)) or None,
        "request_overrides": copy.deepcopy(getattr(parent, "request_overrides", None) or {}),
    }


_BRIDGE_CHILD_ID_RE = re.compile(r"[A-Za-z0-9_.]{1,64}")
_BRIDGE_KEY_BUDGET = 96 - len("hermes-sess:")   # the bridge plugins' `user` cap; past it the sid is hashed (no parent)


def bridge_fork_suffix(parent: Any, child: Any) -> Optional[str]:
    """``fork-<child sid>`` if the bridge reads ``hermes-sess:<parent>-fork-<child>`` as the parent's child (forkKey.js)."""
    psid, csid = getattr(parent, "session_id", None), getattr(child, "session_id", None)
    if (not isinstance(psid, str) or not psid or psid != psid.strip() or not isinstance(csid, str)
            or not _BRIDGE_CHILD_ID_RE.fullmatch(csid) or getattr(child, "api_mode", None) != "chat_completions"):
        return None
    return f"fork-{csid}" if len(psid) + len("-fork-") + len(csid) <= _BRIDGE_KEY_BUDGET else None


#: What a route's 400 taught the parent about its reasoning effort (agent/route_verdicts.py).
_EFFORT_VERDICTS = ("_reasoning_effort_rejected", "_reasoning_effort_levels")


def apply_fork_overlay(child: Any, parent: Any) -> Dict[str, Any]:
    """Make the built child's prefix the parent's: exact system prompt bytes, tools[],
    cache ttl, transcript. Returns the undo snapshot for ``revert_fork_overlay``.

    ``_regate_inherited_child_tier`` / ``_apply_child_cache_ttl`` are NOT run for a fork
    (both rewrite request bytes); the caller skips them."""
    undo = {
        "tools": getattr(child, "tools", None),
        "valid_tool_names": getattr(child, "valid_tool_names", None),
        "_fork_denied_tool_names": getattr(child, "_fork_denied_tool_names", frozenset()),
        "_tool_snapshot_generation": getattr(child, "_tool_snapshot_generation", 0),
        "_cache_ttl": getattr(child, "_cache_ttl", None),
        "_fork_wire_session_id": getattr(child, "_fork_wire_session_id", None),
        "_bridge_route_suffix": getattr(child, "_bridge_route_suffix", None),
        **{name: getattr(child, name) for name in _EFFORT_VERDICTS if hasattr(child, name)},
    }
    child._cached_system_prompt = parent._cached_system_prompt
    child._cached_system_prompt_static = getattr(parent, "_cached_system_prompt_static", None)
    child.session_start = getattr(parent, "session_start", getattr(child, "session_start", None))
    child._cache_ttl = getattr(parent, "_cache_ttl", None)
    # t_60632505: same route, so the effort it refused the parent is refused the fork too: start from that answer
    # instead of one HTTP 400 per fork. It is also what the parent's own requests now send.
    for name in _EFFORT_VERDICTS:
        if hasattr(parent, name):
            setattr(child, name, getattr(parent, name))
    child.tools = copy.deepcopy(getattr(parent, "tools", None) or [])
    # t_91e37407: the parent's tool SCHEMAS ride for the cache (request bytes) and NOT its
    # permissions. ``valid_tool_names`` (what validation and the executor check) stays the child's
    # own policy-filtered leaf set; a schema name outside it is refused by name and never runs.
    schema_names = {t["function"]["name"] for t in child.tools if isinstance(t, dict) and "function" in t}
    child._fork_denied_tool_names = frozenset(schema_names - set(getattr(child, "valid_tool_names", None) or ()))
    child._tool_snapshot_generation = _FROZEN_TOOL_SNAPSHOT_GENERATION
    # Runs as conversation_history through the live send path (canonicalize_replay_history ->
    # ... -> build_prompt_cache_plan), the same chain the parent's request took (P0.3).
    # t_e2e44436: read the capture once (the finalizer may clear it); a fork cut from it hides the turn in
    # flight, so its frame says so (#816). The sentence is in the frame, never the cached prefix.
    turns = getattr(parent, "_fork_turn_prefix", None)
    prefix, child._fork_cut_compacted = fork_cut(parent, turns if isinstance(turns, list) else _parent_history(parent))
    child._fork_history = copy.deepcopy(prefix)
    child._fork_parent_session_id = getattr(parent, "session_id", None)
    child._fork_attempt_note = getattr(parent, "_fork_attempt_note", None)
    from agent.fork_ext.relay_headers import (
        OPENAI_SEAT_PROVIDERS, _on_lane_relay, direct_api_lane, direct_lane_cache_class, fork_seat_lane,
    )
    provider = (getattr(parent, "provider", "") or "").strip().lower()
    direct = direct_api_lane(parent)
    if direct:   # t_c503c92a: "none" = measured no prompt cache, the fork line says "no cache on this lane"
        child._fork_lane_cache = direct_lane_cache_class(parent, provider)
        # The key fork_eligible compared IS the lane: no credential pool may lease the child another key (the
        # parent's prefix is cached under the parent's account). _build_child_agent reads this before its pool.
        child._fork_credential_pinned = True
        child._credential_pool = None
        # Fallback never installs another key on the pinned provider (chat_completion_helpers skips its entries).
        child._fork_pinned_lanes = frozenset({provider, direct})
    if (provider in OPENAI_SEAT_PROVIDERS or direct) and child._fork_parent_session_id:
        # t_c503c92a: a direct lane's cache routing keys (prompt_cache_key, x-grok-conv-id, session id) are the
        # parent's too, so the child's request carries the parent's exact cache scope, not only its bytes.
        # t_99d7ac4a: the parent's session id (cpa account affinity, codex session_id) and cache scope
        # (prompt_cache_key) for the WHOLE child run: a later call on its own id would let cpa pick another
        # account cold. Both are bound to this provider only (relay_headers._fork_wire_binding).
        from agent.prompt_cache_scope import resolve_prompt_cache_scope_safe
        scope = resolve_prompt_cache_scope_safe(parent) or child._fork_parent_session_id
        child._fork_wire_session_id = (provider, child._fork_parent_session_id, scope)
    elif _on_lane_relay(parent) or fork_seat_lane(provider) == "btpx":   # t_39f96e9c, t_5dc686ba: claude-bpx#609 key
        child._bridge_route_suffix = bridge_fork_suffix(parent, child)   # None: refused bridge_fork_key, never cold
        child._fork_wire_session_id = (provider, child._fork_parent_session_id, None) if child._bridge_route_suffix else None
        child._bridge_fork_key_missing = not child._bridge_route_suffix   # cache scope (None) stays the child's
    child._fork_turn_in_flight = isinstance(turns, list) or getattr(parent, "_fork_turn_in_flight", False) is True
    # blackbox turns.fork_parent_json (t_81c46ea5): the parent call the prefix was cut at. Cut = a busy
    # parent's frozen view, or any fork that is not a wake's: the parent's own delegate_task tool call is
    # always inside its turn, whichever rows _parent_history returns. A record never breaks a fork.
    try:
        from plugins.blackbox.fork_floor import parent_facts
        from agent.subagents.child_run import DETACHED_FROM_PARENT_TURN
        cut = child._fork_turn_in_flight or DETACHED_FROM_PARENT_TURN.get() is not parent
        child._fork_parent = parent_facts(parent, cut=cut, now=time.time())
    except Exception:
        child._fork_parent = None
        logger.debug("blackbox fork parent facts failed", exc_info=True)
    child._inherit_mode = "fork"
    return undo


#: Set by a caller whose fork may only call these names (gateway/session_ask.py); None = the leaf policy.
FORK_TOOL_ALLOWLIST: contextvars.ContextVar[Optional[frozenset]] = contextvars.ContextVar(
    "fork_tool_allowlist", default=None)
#: The one thing the allow-list may add to a leaf's own set (children lose the whole kanban toolset): board reads.
_ALLOWLIST_BOARD_READS = frozenset({"kanban_show", "kanban_attachments", "kanban_attachment_read"})


def install_fork(child: Any, parent: Any) -> None:
    """:func:`apply_fork_overlay`, then the caller's allow-list: every other name is denied like a leaf-denied one.
    The request bytes do not change (t_ca2719f5)."""
    apply_fork_overlay(child, parent)
    inherit_seat_binding(child, parent)
    allowed = FORK_TOOL_ALLOWLIST.get()
    if allowed is None:
        return
    schema_names = {t["function"]["name"] for t in child.tools if isinstance(t, dict) and "function" in t}
    child.valid_tool_names = allowed & (set(child.valid_tool_names or ()) | (schema_names & _ALLOWLIST_BOARD_READS))
    child._fork_denied_tool_names = frozenset(schema_names - child.valid_tool_names)


def revert_fork_overlay(child: Any, undo: Dict[str, Any]) -> None:
    for attr, value in undo.items():
        setattr(child, attr, value)
    child._cached_system_prompt = None
    child._cached_system_prompt_static = None
    child._fork_history = None
    child._inherit_mode = None   # a fresh child (t_cbd87e59: never a fold)


# t_8e5ac5a5 (owner 2026-12-08): a wake child of a LIVE parent is always a fork. One whose fork is
# refused (a cold seat, another lane, a request fingerprint that moved) gets NO child: the original
# wake is re-delivered to the parent (the wake runner's _fail, as for a child that died). Counted.
LIVE_PARENT_NO_FORK_TOKEN = "boomerang.live_parent_no_fork"
_live_parent_no_forks = 0
_live_parent_no_forks_lock = threading.Lock()


class LiveParentForkRefused(ValueError):
    """The fork of a live wake parent was refused; no child is built (never a fold of a live parent).
    A ValueError so delegate_task's build path reports it as an error result, not a crash."""

    def __init__(self, reason: str):
        super().__init__(f"{LIVE_PARENT_NO_FORK_TOKEN}: fork refused ({reason}); no child built")
        self.reason = reason


#: Set by the wake runner around its delegate_task call; the builder records a refusal reason here
#: so the runner can tell it from any other build error.
FORK_REFUSAL: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar("boomerang_fork_refusal", default=None)


def live_parent_no_fork_count() -> int:
    """Live wake parents whose fork was refused (original wake re-delivered, no child) since this process started."""
    return _live_parent_no_forks


def is_live_wake_parent(parent: Any) -> bool:
    """True when *parent* is the live agent (or a view cut from it) a boomerang WAKE child is built
    from, i.e. not the route-only parent of ``no_live_parent``."""
    from agent.subagents.child_run import DETACHED_FROM_PARENT_TURN

    return (DETACHED_FROM_PARENT_TURN.get() is parent
            and getattr(parent, "_boomerang_route_source", None) != "session-rehydrated")


def refuse_live_parent_fork(parent: Any, reason: str, *, delegation_id: Any = None, task_index: Any = None) -> None:
    """Count + WARN one refused live-parent fork, record it for the wake runner, and raise."""
    global _live_parent_no_forks
    with _live_parent_no_forks_lock:
        _live_parent_no_forks += 1
        count = _live_parent_no_forks
    logger.warning(
        "%s count=%d parent_session=%s delegation=%s task=%s reason=%s lane=%s", LIVE_PARENT_NO_FORK_TOKEN, count,
        str(getattr(parent, "session_id", "") or "-").replace(" ", "_"),
        str(delegation_id or "-").replace(" ", "_"), "-" if task_index is None else task_index,
        str(reason or "-").replace(" ", "_"), _lane_of(parent),
    )
    holder = FORK_REFUSAL.get()
    if holder is not None:
        holder.append(reason)
    raise LiveParentForkRefused(reason)


def refuse_fork(reason: str, parent: Any, *, delegation_id: Any = None, task_index: Any = None) -> None:
    """THE refusal of a requested fork: log it, then raise (no child). A live wake parent's refusal
    goes to the wake runner (:class:`LiveParentForkRefused`); any other caller gets :class:`ForkRefused`."""
    log_ineligible(reason, parent, delegation_id=delegation_id, task_index=task_index)
    if is_live_wake_parent(parent):
        refuse_live_parent_fork(parent, reason, delegation_id=delegation_id, task_index=task_index)
    raise ForkRefused(reason, parent)


def note_child_route(child: Any, mode: Any, requested: Any) -> None:
    """Stamp the route the child GOT (``child._inherit_route``, blackbox ``turns.inherit_route``) beside the
    route REQUESTED (``child._inherit_route_requested``): ``fork`` or ``none``. They differ never: a requested
    fork that cannot run is refused (:func:`refuse_fork`) before this point."""
    child._inherit_route_requested = "fork" if requested == "fork" else "none"
    child._inherit_route = "fork" if mode == "fork" else "none"


def log_ineligible(reason: str, parent: Any, *, delegation_id: Any = None, task_index: Any = None) -> None:
    """One ``boomerang.fork_ineligible`` line. ``delegation=<id> task=<i>`` ride after the
    original fields (existing greps still match) when the caller knows them, so a mixed
    fork/fresh batch maps per child."""
    extra = ""
    if delegation_id:
        extra += " delegation=" + str(delegation_id).replace(" ", "_")
    if task_index is not None:
        extra += f" task={task_index}"
    logger.info(
        "boomerang.fork_ineligible reason=%s parent_session=%s%s lane=%s",
        reason, str(getattr(parent, "session_id", "") or "-").replace(" ", "_"), extra, _lane_of(parent),
    )


# Spec §5.2 + the v1 autonomous-execution contract (boomerang skill); this exact framing
# passed the INV-4 gate (AC-5, docs/boomerang-v2/evidence/inv4-probes, 19/20, 0/20).
def build_fork_frame(goal: str, parent_session_id: Any, delegation_id: Any,
                     turn_in_flight: bool = False, max_iterations: Any = None, compacted: bool = False,
                     attempt: Any = None) -> str:
    # t_b32a173f: a fork cut from a mid-turn parent (_busy_fork_parent) is told so; the idle frame
    # is unchanged byte for byte. The sentence is in the frame, never the cached prefix.
    in_flight = ("A turn is in flight in the parent and its content is not visible to you.\n"
                 if turn_in_flight else "")
    if compacted:   # t_cba09fbc: the cut is inside the turn in flight, so part of it IS above
        in_flight = ("The turns above stop partway through a turn the parent is still running; its later content is "
                     "not visible to you. That work is the parent's: do not continue it.\n")
    # The fork's iteration cap: the inherited prompt is the parent's, so the frame (uncached) says it.
    from agent.subagents.progress import iteration_cap_note
    cap_note = iteration_cap_note(max_iterations)
    cap_line = f"{cap_note}\n" if cap_note else ""
    attempt_line = f"{attempt}\n" if isinstance(attempt, str) else ""
    return (
        "[BOOMERANG FORK — you are a forked continuation of this same conversation, running in the\n"
        f"background. The turns above are yours. Parent session: {parent_session_id or '-'}. "
        f"Delegation ID: {delegation_id or '-'}.\n"
        f"{in_flight}"
        f"{attempt_line}"
        f"Your task now: {goal} Execute\n"
        "autonomously: make reasonable assumptions, do NOT stop to ask questions. If you hit a genuine\n"
        "blocker, complete what you can and report the blocker in your summary.\n"
        f"{cap_line}"
        "End with the structured handoff: Outcome / Changed / Commands-validation / Blockers.]"
    )


def fork_run_inputs(child: Any, goal: Any) -> Tuple[Any, Optional[List[Dict[str, Any]]]]:
    """``(user_message, conversation_history)`` for the child's run: the frame turn over
    the inherited transcript for a fork, the goal alone otherwise."""
    history = getattr(child, "_fork_history", None)
    if not isinstance(history, list) or not isinstance(goal, str):
        return goal, None
    frame = build_fork_frame(goal, getattr(child, "_fork_parent_session_id", None), getattr(child, "_delegation_id", None),
                             turn_in_flight=getattr(child, "_fork_turn_in_flight", False) is True,
                             max_iterations=getattr(child, "max_iterations", None),
                             compacted=getattr(child, "_fork_cut_compacted", False) is True,
                             attempt=getattr(child, "_fork_attempt_note", None))
    return frame, copy.deepcopy(history)


def _tool_call_ids(msg: Any) -> List[str]:
    if not isinstance(msg, dict):
        return []
    ids = [msg.get("tool_call_id")] if msg.get("role") == "tool" else []
    for tc in msg.get("tool_calls") or []:
        ids.append(tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None))
    return [i for i in ids if i]


def child_generated_messages(messages: Any, history: Any, boundary: Any = None) -> Any:
    """``messages`` minus the inherited fork prefix (Prism f5ff1cc07dca, bec64a4205fe).

    ``run_conversation(conversation_history=history)`` returns history + the child's own
    rows, but the parent's old tool rounds are not the child's execution evidence: they
    must not reach ``tool_trace``, ``output_tail``, the interrupted-partial pick or the
    ``subagent_stop`` hooks. The model request still carries the history; only the result
    is trimmed. Ownership is decided by position, never by content (a child answer equal
    to an old parent answer is still the child's):

    1. ``boundary`` = the turn's exported ``current_turn_user_idx``, computed by the loop
       on the final list after any compression: the turn's own rows start there.
    2. Else the prefix is intact (same roles + tool_call ids, then a user row): slice at
       ``len(history)``.
    3. Else drop only rows carrying an inherited tool_call id (ids are unique per call),
       so no inherited tool round can surface as child evidence and no child row is lost.
    """
    if not isinstance(messages, list) or not isinstance(history, list) or not history:
        return messages
    if (
        isinstance(boundary, int) and not isinstance(boundary, bool) and 0 <= boundary < len(messages)
        and isinstance(messages[boundary], dict) and messages[boundary].get("role") == "user"
    ):
        return messages[boundary:]
    n = len(history)

    def _key(m: Any) -> Tuple[Any, Tuple[str, ...]]:
        return (m.get("role") if isinstance(m, dict) else None, tuple(_tool_call_ids(m)))

    if (
        len(messages) > n
        and isinstance(messages[n], dict) and messages[n].get("role") == "user"
        and all(_key(a) == _key(b) for a, b in zip(messages[:n], history))
    ):
        return messages[n:]
    inherited_ids = {i for m in history for i in _tool_call_ids(m)}
    return [m for m in messages if not (set(_tool_call_ids(m)) & inherited_ids)]


def strip_inherited_from_result(result: Any, history: Any) -> Any:
    """A child-turn result whose ``messages`` holds only that turn's own rows, for EVERY turn
    of a fork child (the first turn over ``history`` and any continuation, e.g. the
    schema-correction retry); a non-fork result (``history`` not a list) is unchanged."""
    if not isinstance(result, dict) or not isinstance(history, list) or not history:
        return result
    messages = result.get("messages")
    trimmed = child_generated_messages(messages, history, result.get("current_turn_user_idx"))
    if trimmed is messages:
        return result
    out = dict(result)
    out["messages"] = trimmed
    return out
