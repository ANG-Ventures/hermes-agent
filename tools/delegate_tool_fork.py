"""Boomerang v2 P2: ``inherit_mode="fork"`` (spec 2026-10-18 §5.1/§5.2, D-8/10/14/16/17/18; D-9 superseded).

A fork child's request prefix is byte-identical to the parent's (same system prompt,
tools[], thinking config, cache ttl, message array through the parent's last complete
assistant turn) so its first request, pinned to the parent's seat (P1), reads the
parent's warm cache. Anything that would make the prefix diverge downgrades to the v1
fold with ``boomerang.fork_ineligible reason=<...>`` (INV-2): a near-fork writes cold
and still claims a saving, so it is never shipped.
"""
from __future__ import annotations

import contextvars
import copy
import json
import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("tools.delegate_tool")

# D-16: fork and branch are one mode.
_MODE_ALIASES = {"fork": "fork", "branch": "fork", "summary": "summary"}
INHERIT_MODES = ("fork", "branch", "summary")

_WARM_MARGIN_S = 300
_TTL_SECONDS = {"1h": 3600, "5m": 300}

# Above any live registry generation, so a compaction-boundary tool refresh cannot
# rebuild the fork's tools[] and break the prefix (same rule as the review fork).
_FROZEN_TOOL_SNAPSHOT_GENERATION = 2_147_483_647


class ForkPinRefused(RuntimeError):
    """The first fork request was refused before any upstream work was accepted."""


def raise_if_fork_pin_refused(agent: Any, error: Any) -> None:
    """Only a relay's explicit 503 refusal can authorize a summary rebuild."""
    if (getattr(agent, "_inherit_mode", None) != "fork" or not getattr(agent, "_fork_rebuild_args", None)
            or not getattr(agent, "_fork_pin_sent", False)):
        return
    from agent.fork_ext.relay_headers import _POOL_AFFINITY_PROVIDERS
    if getattr(agent, "provider", None) not in _POOL_AFFINITY_PROVIDERS:
        return
    headers = getattr(getattr(error, "response", None), "headers", {}) or {}
    if getattr(error, "status_code", None) == 503 and headers.get("x-pool-pin-refused"):
        raise ForkPinRefused("relay refused the first-request seat pin")


def normalize_inherit_mode(value: Any) -> Optional[str]:
    """``"fork"|"branch"`` -> ``"fork"``, ``"summary"`` -> ``"summary"``, None/"" -> None.

    Raises ValueError on anything else so a typo never silently runs a fold."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    mode = _MODE_ALIASES.get(str(value).strip().lower())
    if mode is None:
        raise ValueError(f"inherit_mode must be one of {', '.join(INHERIT_MODES)}; got {value!r}")
    return mode


def resolve_inherit_mode(inherit_context: Any, inherit_mode: Any) -> Optional[str]:
    """Effective mode for one task: None = no inheritance (v1 default, INV-1).

    ``inherit_context=true`` with no mode is ``"summary"`` (D-2/INV-1); an explicit
    mode implies inheritance."""
    mode = normalize_inherit_mode(inherit_mode)
    if mode is not None:
        return mode
    return "summary" if inherit_context else None


def _boomerang_cfg(delegation_cfg: Any) -> Dict[str, Any]:
    boom = delegation_cfg.get("boomerang") if isinstance(delegation_cfg, dict) else None
    return boom if isinstance(boom, dict) else {}


def fork_enabled(delegation_cfg: Any) -> bool:
    from utils import is_truthy_value

    return is_truthy_value(_boomerang_cfg(delegation_cfg).get("fork_enabled"), default=True)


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


def turn_cut_key(agent: Any) -> Tuple[Any, Any]:
    """``(session id, compaction count)``. Stamped when a turn's user row is appended; a different value
    later means the turn's requests went out on a rewritten list, so no stored prefix is provably one
    of them (t_2f738d70)."""
    return (getattr(agent, "session_id", None),
            getattr(getattr(agent, "context_compressor", None), "compression_count", 0))


def last_completed_request_cut(rows: Any) -> Tuple[Optional[List[Dict[str, Any]]], str]:
    """The message list of the LAST COMPLETED request of the in-flight turn: ``(prefix, "ok")`` or
    ``(None, reason)`` (t_2f738d70; owner ruling 2026-12-09, probe t_2fdefa74 comment 585482 (3)).

    u = the last user row, a = the last assistant row after it (the newest response received). The
    request that got that response sent exactly ``rows[:a]``; cutting there drops the answer whose
    tools still run and every result after it, so no tool call is left without its result."""
    if not isinstance(rows, list) or not all(isinstance(m, dict) for m in rows):
        return None, "rows_unreadable"
    u = max((i for i, m in enumerate(rows) if m.get("role") == "user"), default=None)
    if u is None:
        return None, "no_user_row"
    a = max((i for i in range(u + 1, len(rows)) if rows[i].get("role") == "assistant"), default=None)
    if a is None:
        return None, "first_request_unanswered"
    if not rows[a].get("tool_calls") and rows[a].get("finish_reason") != "incomplete":
        return None, "turn_done"   # the final answer is in: the parent forks itself once idle
    prefix = rows[:a]
    if prefix[-1].get("role") not in ("user", "tool") or _has_orphan_tool_calls(prefix):
        return None, "prefix_not_closed"
    return prefix, "ok"


def stored_request_prefix(agent: Any) -> Tuple[Optional[List[Dict[str, Any]]], str]:
    """``last_completed_request_cut`` over the agent's STORED rows (SessionDB). The in-memory list lags
    one request while tools run (agent/turn_tool_round.py); the stored assistant row is flushed before
    its tools start. Any doubt is a reason, never a guess."""
    key = getattr(agent, "_turn_cut_key", None)
    if key is None:
        return None, "turn_key_unknown"
    if key != turn_cut_key(agent):
        return None, "compaction_in_turn"
    db = getattr(agent, "_session_db", None)
    if db is None or not key[0]:
        return None, "no_session_db"
    try:
        rows = db.get_messages_as_conversation(key[0])
    except Exception as exc:
        return None, f"session_db_read_failed:{type(exc).__name__}"
    if key != turn_cut_key(agent):   # compacted while the rows were read
        return None, "compaction_in_turn"
    return last_completed_request_cut(rows)


def _fork_prefix(parent: Any) -> Optional[List[Dict[str, Any]]]:
    """The prefix a fork inherits. A view the busy wake path already cut (``_fork_prefix_cut``) is kept
    as cut: re-cutting it with the finished-turn rule would undo the request cut (t_2f738d70)."""
    history = _parent_history(parent)
    if getattr(parent, "_fork_prefix_cut", False) is True:
        return history if isinstance(history, list) and history else None
    return fork_prefix_messages(history)


def _has_orphan_tool_calls(messages: List[Dict[str, Any]]) -> bool:
    answered = {m.get("tool_call_id") for m in messages if isinstance(m, dict) and m.get("role") == "tool"}
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            for tc in msg.get("tool_calls") or []:
                tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
                if tc_id and tc_id not in answered:
                    return True
    return False


def _parent_history(parent: Any) -> Any:
    history = getattr(parent, "_session_messages", None)
    return getattr(parent, "conversation_history", None) if history is None else history


def fork_eligible(
    parent: Any, rt: Dict[str, Any], delegation_cfg: Any, *, now: Optional[float] = None,
) -> Tuple[bool, str]:
    """Pre-construction eligibility (spec §5.1). Returns ``(ok, reason)``; every predicate
    has its own reason. ``same_request_params`` is checked after construction
    (``request_fingerprint``) because only the built child carries the wire attributes."""
    from agent.chat_completion_helpers import _POOL_SUB_KEY_RE
    from agent.fork_ext.relay_headers import _POOL_AFFINITY_PROVIDERS

    if not fork_enabled(delegation_cfg):
        return False, "fork_enabled"
    # D-17: a fork (any delegated child) may not fork again; it holds the parent's full schema.
    if (getattr(parent, "_delegate_depth", 0) or 0) > 0 or getattr(parent, "side_agent", False) is True:
        return False, "fork_depth"
    provider = (getattr(parent, "provider", "") or "").strip().lower()
    if provider not in _POOL_AFFINITY_PROVIDERS or (rt.get("provider") or "").strip().lower() != provider:
        return False, "same_lane"
    # An assertion, not a choice: build_fork_runtime forced the parent's model.
    if rt.get("model") != getattr(parent, "model", None):
        return False, "same_model"
    seat = getattr(parent, "last_served_by", None)
    if not (isinstance(seat, str) and _POOL_SUB_KEY_RE.fullmatch(seat)):
        return False, "seat_known"
    served_at = getattr(parent, "last_served_at", None)
    # warm: now - last_served_at < ttl - 300. A 5m parent gets a negative window and NEVER
    # forks. INTENTIONAL (spec pass-2 RC-2): forks are for human-paced 1h sessions;
    # machine-paced 5m sources fold. Do not "fix" the margin.
    ttl_s = parent_cache_ttl_seconds(parent)
    now = time.time() if now is None else now
    if not isinstance(served_at, (int, float)) or now - served_at >= ttl_s - _WARM_MARGIN_S:
        return False, "warm"
    prefix = _fork_prefix(parent)
    if not prefix or _has_orphan_tool_calls(prefix):
        return False, "turn_complete"
    if not isinstance(getattr(parent, "_cached_system_prompt", None), str):
        return False, "same_request_params"
    # No prefix-size ceiling (Ace 2026-10-21, supersedes D-9): a fork child over the
    # compaction threshold compacts through the same turn-loop path the parent uses.
    return True, ""


def build_fork_runtime(rt: Dict[str, Any], parent: Any) -> Dict[str, Any]:
    """Force the child runtime to the PARENT's lane/model/thinking config (spec RC-1),
    ignoring delegation.model/provider/reasoning_effort: anything else rewrites bytes."""
    forced = dict(rt)
    forced["model"] = getattr(parent, "model", None)
    forced["reasoning_config"] = copy.deepcopy(getattr(parent, "reasoning_config", None))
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
    return urlunsplit(parts._replace(path=path))


def request_fingerprint(agent: Any) -> Dict[str, str]:
    """Every agent attribute that lands in the cached request prefix (spec §5.1
    ``same_request_params``). Compared parent vs child after construction."""
    from agent.fast_mode import effective_request_overrides

    fields = {
        "model": getattr(agent, "model", None),
        "provider": getattr(agent, "provider", None),
        # A trailing slash on the PATH is the same endpoint (an activated fallback stores ``.../v1/``, its
        # chain entry ``.../v1``); query and fragment are compared as written (t_8e5ac5a5 r2, F54 #6).
        "base_url": _endpoint_key(getattr(agent, "base_url", None)),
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
    }
    child._cached_system_prompt = parent._cached_system_prompt
    child._cached_system_prompt_static = getattr(parent, "_cached_system_prompt_static", None)
    child.session_start = getattr(parent, "session_start", getattr(child, "session_start", None))
    child._cache_ttl = getattr(parent, "_cache_ttl", None)
    child.tools = copy.deepcopy(getattr(parent, "tools", None) or [])
    # t_91e37407: the parent's tool SCHEMAS ride for the cache (request bytes) and NOT its
    # permissions. ``valid_tool_names`` (what validation and the executor check) stays the child's
    # own policy-filtered leaf set; a schema name outside it is refused by name and never runs.
    schema_names = {t["function"]["name"] for t in child.tools if isinstance(t, dict) and "function" in t}
    child._fork_denied_tool_names = frozenset(schema_names - set(getattr(child, "valid_tool_names", None) or ()))
    child._tool_snapshot_generation = _FROZEN_TOOL_SNAPSHOT_GENERATION
    # Runs as conversation_history through the live send path (canonicalize_replay_history ->
    # ... -> build_prompt_cache_plan), the same chain the parent's request took (P0.3).
    child._fork_history = copy.deepcopy(_fork_prefix(parent))
    child._fork_parent_session_id = getattr(parent, "session_id", None)
    child._fork_turn_in_flight = getattr(parent, "_fork_turn_in_flight", False) is True
    child._inherit_mode = "fork"
    return undo


def revert_fork_overlay(child: Any, undo: Dict[str, Any]) -> None:
    for attr, value in undo.items():
        setattr(child, attr, value)
    child._cached_system_prompt = None
    child._cached_system_prompt_static = None
    child._fork_history = None
    child._inherit_mode = "summary"


# t_8e5ac5a5 (owner 2026-12-08): a wake child of a LIVE parent is always a fork. A fold of one is a
# counted fault: this fixed token at WARNING, plus the process counter below.
LIVE_PARENT_FOLD_TOKEN = "boomerang.live_parent_fold"
# t_8e5ac5a5 r1: a live wake parent whose fork is refused (fork_enabled false, a cold seat, a request
# fingerprint that moved) gets NO child: the original wake is re-delivered to the parent (the wake
# runner's _fail, as for a child that died). Counted too.
LIVE_PARENT_NO_FORK_TOKEN = "boomerang.live_parent_no_fork"
_live_parent_folds = 0
_live_parent_no_forks = 0
_live_parent_folds_lock = threading.Lock()


class LiveParentForkRefused(ValueError):
    """The fork of a live wake parent was refused; no child is built (never a fold of a live parent).
    A ValueError so delegate_task's build path reports it as an error result, not a crash."""

    def __init__(self, reason: str):
        super().__init__(f"{LIVE_PARENT_NO_FORK_TOKEN}: fork refused ({reason}); no child built")
        self.reason = reason


#: Set by the wake runner around its delegate_task call; the builder records a refusal reason here
#: so the runner can tell it from any other build error.
FORK_REFUSAL: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar("boomerang_fork_refusal", default=None)


def live_parent_fold_count() -> int:
    """Folds of a live wake parent since this process started."""
    return _live_parent_folds


def live_parent_no_fork_count() -> int:
    """Live wake parents whose fork was refused (original wake re-delivered, no child) since this process started."""
    return _live_parent_no_forks


def is_live_wake_parent(parent: Any) -> bool:
    """True when *parent* is the live agent (or a view cut from it) a boomerang WAKE child is built
    from, i.e. not the session-DB rehydration of ``no_live_parent``."""
    from tools.delegate_tool_child_run import DETACHED_FROM_PARENT_TURN

    return (DETACHED_FROM_PARENT_TURN.get() is parent
            and getattr(parent, "_boomerang_route_source", None) != "session-rehydrated")


def refuse_live_parent_fork(parent: Any, reason: str, *, delegation_id: Any = None, task_index: Any = None) -> None:
    """Count + WARN one refused live-parent fork, record it for the wake runner, and raise."""
    global _live_parent_no_forks
    with _live_parent_folds_lock:
        _live_parent_no_forks += 1
        count = _live_parent_no_forks
    logger.warning(
        "%s count=%d parent_session=%s delegation=%s task=%s reason=%s", LIVE_PARENT_NO_FORK_TOKEN, count,
        str(getattr(parent, "session_id", "") or "-").replace(" ", "_"),
        str(delegation_id or "-").replace(" ", "_"), "-" if task_index is None else task_index,
        str(reason or "-").replace(" ", "_"),
    )
    holder = FORK_REFUSAL.get()
    if holder is not None:
        holder.append(reason)
    raise LiveParentForkRefused(reason)


def note_child_route(child: Any, parent: Any, mode: Any, *, reason: str = "", delegation_id: Any = None,
                     task_index: Any = None) -> None:
    """Stamp the route the child actually GOT (``child._inherit_route``, blackbox ``turns.inherit_route``):
    ``fork``; ``fold`` (a summary of the parent's history was inherited); ``none`` (nothing inherited,
    e.g. an empty parent transcript); or ``fold_live_parent`` when a boomerang WAKE child folds although
    its parent is a live agent. That last one is the counted fault."""
    global _live_parent_folds
    route = {"fork": "fork", "summary": "fold"}.get(mode, "none")
    if route == "fold" and is_live_wake_parent(parent):
        route = "fold_live_parent"
        with _live_parent_folds_lock:
            _live_parent_folds += 1
            count = _live_parent_folds
        logger.warning(
            "%s count=%d parent_session=%s delegation=%s task=%s reason=%s", LIVE_PARENT_FOLD_TOKEN, count,
            str(getattr(parent, "session_id", "") or "-").replace(" ", "_"),
            str(delegation_id or "-").replace(" ", "_"), "-" if task_index is None else task_index,
            str(reason or "requested_summary").replace(" ", "_"),
        )
    child._inherit_route = route


def log_ineligible(reason: str, parent: Any, *, delegation_id: Any = None, task_index: Any = None) -> None:
    """One ``boomerang.fork_ineligible`` line. ``delegation=<id> task=<i>`` ride after the
    original fields (existing greps still match) when the caller knows them, so a mixed
    fork/fold batch maps per child."""
    extra = ""
    if delegation_id:
        extra += " delegation=" + str(delegation_id).replace(" ", "_")
    if task_index is not None:
        extra += f" task={task_index}"
    logger.info(
        "boomerang.fork_ineligible reason=%s parent_session=%s%s",
        reason, str(getattr(parent, "session_id", "") or "-").replace(" ", "_"), extra,
    )


# Spec §5.2 + the v1 autonomous-execution contract (boomerang skill); this exact framing
# passed the INV-4 gate (AC-5, docs/boomerang-v2/evidence/inv4-probes, 19/20, 0/20).
def build_fork_frame(goal: str, parent_session_id: Any, delegation_id: Any,
                     turn_in_flight: bool = False) -> str:
    # t_b32a173f: a fork cut from a mid-turn parent (_busy_fork_parent) is told so; the idle frame
    # is unchanged byte for byte. The sentence is in the frame, never the cached prefix. t_2f738d70: the
    # cut is the parent's last completed request, so the turn's start is visible and only its newer calls are not.
    in_flight = ("The parent's turn is still running; tool calls it started after this point are not visible to you.\n"
                 if turn_in_flight else "")
    return (
        "[BOOMERANG FORK — you are a forked continuation of this same conversation, running in the\n"
        f"background. The turns above are yours. Parent session: {parent_session_id or '-'}. "
        f"Delegation ID: {delegation_id or '-'}.\n"
        f"{in_flight}"
        f"Your task now: {goal} Execute\n"
        "autonomously: make reasonable assumptions, do NOT stop to ask questions. If you hit a genuine\n"
        "blocker, complete what you can and report the blocker in your summary.\n"
        "End with the structured handoff: Outcome / Changed / Commands-validation / Blockers.]"
    )


def fork_run_inputs(child: Any, goal: Any) -> Tuple[Any, Optional[List[Dict[str, Any]]]]:
    """``(user_message, conversation_history)`` for the child's run: the frame turn over
    the inherited transcript for a fork, the goal alone otherwise."""
    history = getattr(child, "_fork_history", None)
    if not isinstance(history, list) or not isinstance(goal, str):
        return goal, None
    frame = build_fork_frame(goal, getattr(child, "_fork_parent_session_id", None), getattr(child, "_delegation_id", None),
                             turn_in_flight=getattr(child, "_fork_turn_in_flight", False) is True)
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
