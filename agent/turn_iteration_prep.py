"""Outer-iteration bookkeeping for the conversation turn loop, in call order:
``begin_iteration`` (pending redirect, interrupt / review-budget / iteration-budget exits),
``prepare_iteration`` (``agent:step`` callback, skill-nudge counter, pre-API ``/steer`` drain as a
standalone user row appended after a live tool-result tail, run-budget wrap-up notice, tool_call
argument sanitization, interrupt-placeholder ghost-row neutralisation, role-alternation repair),
``announce_api_call`` (verbose summary / quiet spinner) and, after the retry loop,
``apply_retry_restarts`` (consumes the ``TurnRetryState`` restart flags). Nothing here
imports ``agent.conversation_loop`` at module level (cycle)."""

from __future__ import annotations

import logging
import random
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Dict, List, Tuple

from agent import execution
from agent.display import KawaiiSpinner
from agent.interrupt_control import (
    interrupt_issuer, interrupted_during_api_call_reason, redirect_row_display_metadata, steer_senders, SteerPart)
from agent.turn_author import contributions, join_turn_messages, joined_messages, note_corrections
from agent.turn_context import drop_stale_api_content
from agent.turn_context_compaction import _reanchor
from agent.turn_truncation import boosted_output_cap

logger = logging.getLogger("agent.conversation_loop")


def _anchors_current_turn(messages: Any, idx: Any, user_message: Any, turn_uid: Any = None) -> bool:
    """True when ``messages[idx]`` is this turn's user row: with a staged ``turn_uid`` the row holding it (-1 once
    no row does: fails closed), else verbatim, or its user-originated view."""
    if isinstance(turn_uid, str) and turn_uid:
        from session_rules.turns import turn_row_index
        return isinstance(idx, int) and turn_row_index(messages, turn_uid) == idx
    if not isinstance(idx, int) or not 0 <= idx < len(messages):
        return False
    msg = messages[idx]
    if not (isinstance(msg, dict) and msg.get("role") == "user"):
        return False
    if msg.get("content") == user_message:
        return True
    from session_rules.turns import user_originated_turn_view

    view = user_originated_turn_view(msg, requests=True)
    return view is not None and view.get("content") == user_message

ITERATION_BUDGET_WARNING_TEMPLATE = (
    "[SYSTEM NOTICE — iteration budget checkpoint] You have used {used} of {maximum} "
    "iterations. Checkpoint durable progress now, then continue the task; do not stop "
    "solely because of this warning."
)


def _maybe_inject_iteration_budget_warning(agent: Any, messages: Any) -> bool:
    """Append the opt-in one-shot warning to the newest tool result."""
    from agent.delegation_context import is_dispatcher_owned_worker_context

    # Cancellation results still need persistence, but must not urge more work.
    if getattr(agent, "_interrupt_requested", False):
        return False

    ratio = getattr(agent, "budget_warning_ratio", None)
    kanban_worker = (
        bool(execution.current().task_id)
        and is_dispatcher_owned_worker_context()
        and "kanban_complete" in getattr(agent, "valid_tool_names", ())
    )
    if ratio is None and kanban_worker:
        ratio = 0.9
    budget = getattr(agent, "iteration_budget", None)
    if (
        ratio is None
        or budget is None
        or budget.max_total <= 1
        or budget.max_total >= sys.maxsize
        or getattr(agent, "_iteration_budget_warning_injected", False)
        or budget.used < min(ratio * budget.max_total, budget.max_total - 1)
    ):
        return False
    notice = ITERATION_BUDGET_WARNING_TEMPLATE.format(
        used=budget.used, maximum=budget.max_total
    )
    if kanban_worker:
        notice += (
            " While tools are still available, call kanban_complete only if all task "
            "requirements are verified, or kanban_request_review if it is ready for "
            "review; otherwise persist a kanban_comment handoff and "
            "continue. A diff or commit alone is not completion evidence."
        )
    # Only the current tool-result tail is mutable; an older turn may already be cached.
    from agent.context_compressor import _DB_PERSISTED_MARKER
    if (not messages or messages[-1].get("role") != "tool"
            or messages[-1].get(_DB_PERSISTED_MARKER)):
        return False
    message = messages[-1]
    content = message.get("content", "")
    if isinstance(content, str):
        message["content"] = content + f"\n\n{notice}"
    elif isinstance(content, list) or content is None:
        message["content"] = [*(content or []), {"type": "text", "text": notice}]
    else:
        return False
    drop_stale_api_content(message)
    agent._iteration_budget_warning_injected = True
    return True


@dataclass
class IterationPrep:
    """Always ``action == "fallthrough"``. ``messages`` is the (possibly filtered) transcript
    and ``request_logger`` the per-request logger the caller keeps using."""

    action: str
    messages: Any
    request_logger: Any
    current_turn_user_idx: Any


# Retire hidden interrupt placeholders whose text the model echoes on replay
# (#81841 for the scaffold, #132949 for the placeholder). A hidden row still
# reaches the provider as assistant content; a natural-language phrase in that
# position is reproduced verbatim. The row is never dropped: removal can form
# ``tool -> user`` (#48879) or ``user -> user``, which repair then merges —
# losing the second row's checkpoint ``api_content``. Neutralise a copy instead.
def _neutralise_replay_echo_ghosts(seq: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """(new list, neutralised); never mutates ``seq`` or its row dicts."""
    from agent.agent_runtime_helpers_placeholders import (
        _INTERRUPTED_PLACEHOLDER,
        _LEGACY_INTERRUPTED_PLACEHOLDER,
    )
    from agent.conversation_loop import _INTERRUPT_SCAFFOLD_MARKER
    # Retire only spellings that predate the #132949 wording change: the scaffold
    # (#81841) and the old placeholder, both reproduced verbatim. The current
    # placeholder is the post-fix value — it stays (this is also what
    # neutralisation rewrites to, so the rewrite does not retrigger the filter).
    hazards = {_INTERRUPT_SCAFFOLD_MARKER, _LEGACY_INTERRUPTED_PLACEHOLDER}
    neutralised = 0
    out: list[dict[str, Any]] = []
    for m in seq:
        if (
            m.get("display_kind") == "hidden" and m.get("role") == "assistant"
            and any(isinstance(m.get(k), str) and m[k].strip() in hazards for k in ("content", "api_content"))
        ):
            m = {**m, "content": "", "api_content": _INTERRUPTED_PLACEHOLDER}
            neutralised += 1
        out.append(m)
    return (out if neutralised else seq), neutralised


def prepare_iteration(
    agent: Any, *, messages: Any, api_call_count: Any, user_message: Any = None, current_turn_user_idx: Any = None,
) -> IterationPrep:
    """Prepare ``messages`` for this iteration in the original order. Every mutation here is
    cache-safe by construction: steer text is appended as a new (not yet persisted) user row, the ghost-row
    filter neutralises copies of hidden interrupt placeholders, and repair runs BEFORE the request build."""
    from agent.conversation_loop import _maybe_inject_run_budget_wrapup

    # nous.anthropic_wire=auto: a wire switch decided from the previous response lands here,
    # before this iteration's request is built and with nothing in flight.
    if getattr(agent, "_nous_wire_pending", None):
        from agent.nous_wire import apply_pending_wire_switch
        apply_pending_wire_switch(agent)

    # Fire step_callback for gateway hooks (agent:step event).
    if agent.step_callback is not None:
        try:
            agent.step_callback(api_call_count, _previous_tool_round(messages))
        except Exception as _step_err:
            logger.debug("step_callback error (iteration %s): %s", api_call_count, _step_err)

    # Tool-calling iterations for the skill nudge; resets whenever skill_manage is used.
    if (agent._skill_nudge_interval > 0 and "skill_manage" in agent.valid_tool_names
            and agent._turn_counts_for_review):
        agent._iters_since_skill += 1

    # Nous agent keys live ~1 h and a single turn can run for hours: adopt the keepalive's fresh
    # key before the one in hand expires (local JWT exp read; no network unless inside the skew)
    # instead of letting this iteration's request 401. With many agents sharing the hour that
    # 401 was a storm, and the pool benched the sole credential for all of them.
    agent._adopt_nous_key_before_expiry()

    # Deliver a /steer sent during the last API call THIS iteration, but only when a tool result
    # is the live tail: it is appended there as a standalone user row (never smeared onto the
    # tool row, never inserted before a row already sent or persisted). Otherwise it stays buffered
    # for the post-tool drain or the turn-end hand-back, so no such row is ever reordered.
    _deliver_pending_steer_at_tool_tail(agent, messages, current_turn_user_idx)

    # One-shot run-budget wrap-up notice at 80% of agent.run_budget_seconds, appended to the
    # newest tool result of the CURRENT turn; off with no budget. The turn bound matters: the
    # steer row just inserted above is a ``role:user`` row, and an unbounded scan would stop
    # there and never find the tool result (fork #1496 placement contract).
    if getattr(agent, "run_budget_seconds", None):
        _maybe_inject_run_budget_wrapup(agent, messages, current_turn_user_idx)

    # Appended to the newest tool result; never a synthetic user/system row.
    _maybe_inject_iteration_budget_warning(agent, messages)

    request_logger = getattr(agent, "logger", None) or logger  # same name as the origin module
    # Per-agent validation cursor skips re-parsing tool_call args already validated.
    # Identity-keyed; a rewritten list breaks the prefix match and forces a re-scan.
    _sanitize_cursor = getattr(agent, "_sanitize_args_cursor", None)
    if _sanitize_cursor is None:
        _sanitize_cursor = {}
        with suppress(Exception):
            agent._sanitize_args_cursor = _sanitize_cursor
    repaired_tool_calls = agent._sanitize_tool_call_arguments(
        messages, logger=request_logger, session_id=agent.session_id, cursor=_sanitize_cursor
    )
    if repaired_tool_calls > 0:
        # In-place arg repair may have popped _DB_PERSISTED_MARKER off stamped live dicts;
        # force a full flush scan so the repaired rows are rewritten.
        agent._db_flush_scan_prefix = None
        request_logger.info(
            "Sanitized %s corrupted tool_call arguments before request (session=%s)",
            repaired_tool_calls,
            agent.session_id or "-",
        )

    # Fork image-lifecycle invariant: image parts must not survive before the current-turn
    # boundary (prior-turn media is degraded at turn start). Warn once per turn when they do —
    # the byte-cap preflight then remediates them, but the leak itself is a bug to surface.
    if (
        not getattr(agent, "_prior_image_invariant_warned", False)
        and isinstance(current_turn_user_idx, int) and current_turn_user_idx > 0
    ):
        from agent.tool_dispatch_helpers import _count_multimodal_image_parts

        _stale_prior_images = _count_multimodal_image_parts(messages[:current_turn_user_idx])
        if _stale_prior_images:
            agent._prior_image_invariant_warned = True
            logger.warning(
                "%simage lifecycle invariant violated: %d image part(s) "
                "remained before the current-turn boundary (session=%s)",
                agent.log_prefix, _stale_prior_images, agent.session_id or "none",
            )

    messages, _echo_neutralised = _neutralise_replay_echo_ghosts(messages)
    if _echo_neutralised:
        request_logger.info(
            "Neutralised %d interrupt-placeholder row(s) before request (session=%s)",
            _echo_neutralised, agent.session_id or "-",
        )

    # Repair malformed role alternation (tool→user / user→user tails): providers
    # return empty content on them and the empty-retry loop spins. The _with_cursor
    # variant also recomputes the SessionDB flush cursor after compaction.
    from agent.agent_runtime_helpers import repair_message_sequence_with_cursor
    repaired_seq = repair_message_sequence_with_cursor(agent, messages)
    if repaired_seq > 0:
        request_logger.info(
            "Repaired %s message-alternation violations before request (session=%s)",
            repaired_seq,
            agent.session_id or "-",
        )
        # The merge shrank the list, so the index recorded at turn start can point past this
        # turn's user row: prefetch would inject into a historical row and index-settling hosts
        # (hermes-webui) would write the current turn to the FRONT of the context. Re-anchor as
        # the compression-restart path does (last verbatim row wins, never a historical copy);
        # without the text the index cannot be re-derived and is left detectably stale.
        if user_message is not None:
            _reanchored_idx = _reanchor(agent, messages, user_message)
            if _reanchored_idx != current_turn_user_idx:
                request_logger.info(
                    "Re-anchored current_turn_user_idx %s -> %s after alternation repair (session=%s)",
                    current_turn_user_idx, _reanchored_idx, agent.session_id or "-",
                )
                current_turn_user_idx = _reanchored_idx
    # Mid-turn compaction (post-tool gate, overflow restart, recovery) rebuilds ``messages`` without
    # handing back a new index. A stale index splits the request's replay prefix inside this turn's
    # tool rows: prefix canonicalization then drops the assistant tool_call whose result fell past the
    # split, the orphaned result is sanitized away, and the model silently loses tool output that
    # state.db still holds. A valid index always lands on this turn's user row; re-anchor otherwise.
    if user_message is not None and not _anchors_current_turn(
            messages, current_turn_user_idx, user_message, agent._current_turn_message_uid):
        _reanchored_idx = _reanchor(agent, messages, user_message)
        request_logger.info(
            "Re-anchored stale current_turn_user_idx %s -> %s (session=%s)",
            current_turn_user_idx, _reanchored_idx, agent.session_id or "-",
        )
        current_turn_user_idx = _reanchored_idx
    # t_e2e44436: the finished turns this request is built from, for a fork cut mid-turn: a NEW list
    # of the SAME repaired row objects before the loop's own turn boundary. Never the live list, never
    # a copied row, nothing matched by text. Cleared at turn end (turn_finalizer, run_conversation). No
    # anchor (None, or reanchor's -1 for "no user row") leaves the fork on main's path.
    agent._fork_turn_prefix = (messages[:current_turn_user_idx]
                               if isinstance(current_turn_user_idx, int) and current_turn_user_idx >= 0 else None)
    agent._fork_turn_prompt = agent._cached_system_prompt   # t_444f25a0: the prompt those rows are cached under
    # t_cba09fbc: a compaction can fold every finished answer AND this turn's user row into the summary, so the
    # list above holds nothing to cut at for the rest of the turn. The rows of the first request after the
    # compaction, through their last closed tool round, are a prefix the parent caches: the fork's fallback cut,
    # used once that request is served (fork_cut).
    if agent._fork_compaction_pending is True:
        from tools.delegate_tool_fork import closed_round_prefix
        agent._fork_compaction_pending = False
        agent._fork_compacted_prefix, agent._fork_compacted_at = closed_round_prefix(messages), time.time()
    return IterationPrep(
        action="fallthrough", messages=messages, request_logger=request_logger,
        current_turn_user_idx=current_turn_user_idx,
    )


def _previous_tool_round(messages: Any) -> list:
    """The newest assistant tool_calls batch with each call's result, for ``agent:step``."""
    for _idx, _m in enumerate(reversed(messages)):
        if _m.get("role") == "assistant" and _m.get("tool_calls"):
            _results_by_id = {}
            for _tm in messages[len(messages) - _idx:]:
                if _tm.get("role") != "tool":
                    break
                _tcid = _tm.get("tool_call_id")
                if _tcid:
                    _results_by_id[_tcid] = _tm.get("content", "")
            return [
                {
                    "name": tc["function"]["name"],
                    "result": _results_by_id.get(tc.get("id")),
                    "arguments": tc["function"].get("arguments"),
                }
                for tc in _m["tool_calls"]
                if isinstance(tc, dict)
            ]
    return []


def _deliver_pending_steer_at_tool_tail(agent: Any, messages: Any, current_turn_user_idx: Any = None) -> bool:
    """Drain the pending steer and add it as a standalone user row, only when a tool result is
    the live tail. Otherwise drain nothing: the steer stays in its buffer, tickets and order
    untouched, for ``apply_pending_steer_to_tool_results`` or the turn finalizer's hand-back.
    Never inserts before a row that was already sent or flushed append-only (an earlier turn's, a
    redirect correction's): the live request would differ from every replay of state.db and break
    the prompt cache.

    Fork #1496: this turn's tool result is still the live tail when only synthetic nudges
    (``_is_ephemeral_scaffolding``: never persisted) follow it; the steer goes before them, right
    after the result, instead of waiting for a separate later turn."""
    from agent.conversation_loop import _current_turn_tail_tool_index
    from session_rules.recovery import trailing_tool_run_has_receipt
    from session_rules.turns import _is_ephemeral_scaffolding
    at = len(messages)
    if not trailing_tool_run_has_receipt(messages):
        tail = _current_turn_tail_tool_index(messages, current_turn_user_idx)
        if tail is None or not all(_is_ephemeral_scaffolding(m) for m in messages[tail + 1:]):
            return False
        at = tail + 1
        if not trailing_tool_run_has_receipt(messages[:at]):
            return False
    # Fork: steer references commit only where the steer is injected (t_e74ebaf9), and a delegate child's
    # steer ledger settles once a model reads the row (#1585/#1595).
    from agent.agent_runtime_helpers import commit_steer_refs_at_injection, note_steer_injected
    from agent.gateway_notice import insert_gateway_notice
    commit_steer_refs_at_injection(agent, True)
    noticed = insert_gateway_notice(agent, messages, at)  # a steer drained below goes in ahead of it
    steer_text = agent._drain_pending_steer()
    if not steer_text:
        return noticed
    from agent.interrupt_control import notify_steer_drained
    from agent.voice_turn_route import spoken_steer_row
    messages.insert(at, spoken_steer_row(agent, steer_text))
    note_steer_injected(agent, steer_text)
    logger.info("Delivered /steer to agent (pre-API, at message index %d) (%d chars)", at, len(steer_text))
    notify_steer_drained(agent, steer_text, "before_request")
    return True


@dataclass
class ApiCallAnnouncement:
    """Always ``action == "fallthrough"``; ``thinking_spinner`` is the started raw spinner or
    None (TUI widget / streaming consumers / verbose mode)."""

    action: str
    thinking_spinner: Any


def announce_api_call(
    agent: Any, *, messages: Any, api_messages: Any, api_call_count: Any, approx_tokens: Any,
    total_chars: Any,
) -> ApiCallAnnouncement:
    """Print the request summary (verbose) or start the quiet-mode thinking indicator."""
    thinking_spinner = None
    if not agent.quiet_mode:
        agent._vprint(f"\n{agent.log_prefix}🔄 Making API call #{api_call_count}/{agent.max_iterations}...")
        agent._vprint(f"{agent.log_prefix}   📊 Request size: {len(api_messages)} messages, ~{approx_tokens:,} tokens (~{total_chars:,} chars)")
        agent._vprint(f"{agent.log_prefix}   🔧 Available tools: {len(agent.tools) if agent.tools else 0}")
    else:
        # Animated thinking spinner in quiet mode
        face = random.choice(KawaiiSpinner.get_thinking_faces())
        verb = random.choice(KawaiiSpinner.get_thinking_verbs())
        if agent.thinking_callback:
            # CLI TUI mode: use prompt_toolkit widget instead of raw spinner
            # (works in both streaming and non-streaming modes)
            agent.thinking_callback(f"{face} {verb}...")
        elif not agent._has_stream_consumers() and agent._should_start_quiet_spinner():
            # Raw KawaiiSpinner only when no streaming consumers and the
            # spinner output has a safe sink.
            spinner_type = random.choice(['brain', 'sparkle', 'pulse', 'moon', 'star'])
            thinking_spinner = KawaiiSpinner(f"{face} {verb}...", spinner_type=spinner_type, print_fn=agent._print_fn)
            thinking_spinner.start()

    # Log request details if verbose
    if agent.verbose_logging:
        logging.debug(f"API Request - Model: {agent.model}, Messages: {len(messages)}, Tools: {len(agent.tools) if agent.tools else 0}")
        logging.debug(f"Last message role: {messages[-1]['role'] if messages else 'none'}")
        logging.debug(f"Total message size: ~{approx_tokens:,} tokens")
    return ApiCallAnnouncement(action="fallthrough", thinking_spinner=thinking_spinner)


@dataclass
class IterationStart:
    """``action``: ``"fallthrough"`` (run the iteration) or ``"break"`` (turn ends: interrupt,
    review input budget or iteration budget exhausted — ``_turn_exit_reason`` set)."""

    action: str
    original_user_message: Any
    api_call_count: Any
    interrupted: Any
    _turn_exit_reason: Any
    active_system_prompt: Any = None


def begin_iteration(
    agent: Any, *, messages: Any, conversation_history: Any, original_user_message: Any,
    api_call_count: Any, interrupted: Any, _turn_exit_reason: Any, active_system_prompt: Any = None,
) -> IterationStart:
    """Iteration entry in the original order: apply a pending redirect, apply a pending kanban
    ``set-model --live`` route (fork), reset the checkpoint dedup, then the interrupt /
    review-budget / iteration-budget exits. ``api_call_count`` is incremented here (the grace
    call consumes its flag instead of the budget)."""
    from agent.conversation_loop import (
        _apply_active_turn_redirect, _review_input_budget_exhausted
    )

    def _verdict(action: str) -> IterationStart:
        return IterationStart(
            action=action, original_user_message=original_user_message,
            api_call_count=api_call_count, interrupted=interrupted,
            _turn_exit_reason=_turn_exit_reason, active_system_prompt=active_system_prompt,
        )

    _redirect_text = agent._drain_pending_redirect()
    if _redirect_text:
        # A steer accepted while a tool result is still the tail lands there first; once the
        # correction rows follow, the tail is no longer a tool result and an insert would bury it.
        _deliver_pending_steer_at_tool_tail(agent, messages)
        _apply_active_turn_redirect(agent, messages, _redirect_text)
        join_turn_messages(agent, vars(agent).get("_redirect_last_drain_parts") or [SteerPart(None, _redirect_text)])
        if isinstance(original_user_message, str):
            note_corrections(agent, original_user_message, vars(agent).get("_redirect_last_drain_words") or ())
            original_user_message = (
                f"{original_user_message}\n\n" f"User correction during the turn: {_redirect_text}"
            )
        from agent.interrupt_control import (
            detach_undispatched_steer_rows,
            reattach_undispatched_steer_rows,
        )
        _detached_steers = detach_undispatched_steer_rows(agent, messages, ticketed_only=True)
        try:
            agent._persist_session(messages, conversation_history)
        finally:
            reattach_undispatched_steer_rows(messages, _detached_steers)

    # Kanban ``set-model --live`` (fork, t_033a3bb1): switch this worker's provider/model/effort
    # in place between two provider calls. No-op (one env read) outside a kanban worker; never
    # raises. Returns the system prompt to use from here on (identity lines rewritten on a switch).
    from hermes_cli.kanban_worker_route import apply_pending_live_route

    active_system_prompt = apply_pending_live_route(
        agent, iteration=api_call_count + 1, active_system_prompt=active_system_prompt,
    )

    # Reset per-turn checkpoint dedup so each iteration can take one snapshot.
    agent._checkpoint_mgr.new_turn()

    if agent._interrupt_requested:
        interrupted = True
        _issuer = interrupt_issuer(agent)
        _turn_exit_reason = f"interrupted_by_system({_issuer})" if _issuer else "interrupted_by_user"
        if not agent.quiet_mode:
            agent._safe_print("\n⚡ Breaking out of tool loop due to interrupt...")
        return _verdict("break")

    # Aggregate input budget for detached auxiliary forks bounds the whole review, not
    # each request; checked between iterations so the crossing request's writes landed.
    if _review_input_budget_exhausted(agent):
        _turn_exit_reason = "review_input_budget_exhausted"
        if not agent.quiet_mode:
            agent._safe_print(
                f"\n⏹️  Review input budget exhausted "
                f"({int(agent.session_input_tokens):,} tokens) — stopping "
                f"the review tool loop before the next provider call.", diagnostic=True,
            )
        return _verdict("break")

    api_call_count += 1
    agent._api_call_count = api_call_count
    agent._touch_activity(f"starting API call #{api_call_count}")

    # Grace call: budget exhausted but the model gets one more call. Consume the
    # flag so the loop exits after this iteration regardless of outcome.
    if agent._budget_grace_call:
        # Exhaustion retains one toolless grace call regardless of whether an opt-in
        # checkpoint was emitted; the warning never extends the hard budget.
        agent._budget_grace_call = False
    elif not agent.iteration_budget.consume():
        _turn_exit_reason = "budget_exhausted"
        if not agent.quiet_mode:
            agent._safe_print(f"\n⚠️  Iteration budget exhausted ({agent.iteration_budget.used}/{agent.iteration_budget.max_total} iterations used)", diagnostic=True)
        return _verdict("break")
    return _verdict("fallthrough")


@dataclass
class RetryRestartVerdict:
    """``action``: ``"fallthrough"`` (a response is ready — process it), ``"continue"``
    (a restart flag re-issues the iteration: redirect / compressed / rebuilt-for-fallback /
    length continuation) or ``"break"`` (turn ends: interrupted, non-actionable compaction
    handoff, or every retry exhausted without a response)."""

    action: str
    current_turn_user_idx: Any
    final_response: Any
    retry_count: Any
    restart_count: Any
    api_call_count: Any
    _preflight_compression_blocked: Any
    _turn_exit_reason: Any


def apply_retry_restarts(
    agent: Any, *, _retry: Any, response: Any, interrupted: Any, messages: Any,
    conversation_history: Any, user_message: Any, api_kwargs: Any, current_turn_user_idx: Any,
    final_response: Any, retry_count: Any, max_retries: Any, api_call_count: Any,
    restart_count: Any, length_continue_retries: Any,
    _preflight_compression_blocked: Any, _turn_exit_reason: Any,
    restart_routes: Any = None,
) -> RetryRestartVerdict:
    """Consume the ``TurnRetryState`` restart flags after the retry loop, in the original
    priority order. Refunds the iteration budget/count for restarts that produced no valid
    assistant item; ``restart_with_rebuilt_messages`` is the single consumer that clears
    ``_preflight_compression_blocked`` so the fallback gets a fresh preflight (#84733).

    The two refunding restart paths (redirect and rebuilt-for-fallback) are bounded by
    ``max_retries`` via ``restart_count`` (restarts since the last response) so a runaway
    interrupt/redirect that keeps re-arming a restart flag cannot refund the budget
    forever and hold the turn lease indefinitely."""

    from agent.conversation_loop import (
        _HANDOFF_SKIP_FINAL_RESPONSE, _should_skip_model_call_for_reference_handoff
    )

    def _verdict(action: str) -> RetryRestartVerdict:
        return RetryRestartVerdict(
            action=action, current_turn_user_idx=current_turn_user_idx,
            final_response=final_response, retry_count=retry_count, restart_count=restart_count,
            api_call_count=api_call_count,
            _preflight_compression_blocked=_preflight_compression_blocked,
            _turn_exit_reason=_turn_exit_reason,
        )

    if _retry.restart_with_redirected_messages:
        restart_count += 1
        if restart_count > max_retries:
            # A redirect/interrupt keeps re-arming this flag: stop refunding the iteration
            # budget and re-issuing the same logical iteration, or a runaway turn holds the
            # turn lease indefinitely (redirect restarts previously had no bound).
            _turn_exit_reason = "redirect_restart_limit_exceeded"
            logger.warning(
                "Redirected-message restart limit (%s) exceeded; ending turn instead of "
                "refunding the iteration budget indefinitely.",
                max_retries,
            )
            # The correction that tripped the cap was never applied; hand it back as the
            # next user turn (result["pending_steer"]) instead of losing it to clear_interrupt().
            _unapplied = agent._drain_pending_redirect(unapplied=True)
            if _unapplied:
                from agent.voice_turn_route import spoken_mode
                _voice = spoken_mode(vars(agent).get("_redirect_last_drain_voices") or [None])
                _words = vars(agent).get("_redirect_last_drain_words") or ()
                _shared = vars(agent).get("_redirect_last_drain_shared", False)
                _record = redirect_row_display_metadata(agent, _unapplied).get("inbound_record")
                _message = joined_messages(contributions(vars(agent).get("_redirect_last_drain_parts") or ()))
                with steer_senders(None, tuple(_words), _shared, _record, _message):
                    agent.steer(_unapplied, **({"voice": _voice} if _voice else {}))
            return _verdict("break")
        # Cancelled request produced no valid assistant item: reuse the same logical
        # iteration after the outer loop appends partial context + correction.
        api_call_count -= 1
        agent.iteration_budget.refund()
        _retry.restart_with_redirected_messages = False
        return _verdict("continue")

    if interrupted:
        _turn_exit_reason = interrupted_during_api_call_reason(agent)
        return _verdict("break")

    if _retry.restart_with_compressed_messages:
        api_call_count -= 1
        agent.iteration_budget.refund()
        # Compression restarts count toward the retry limit so a compression that
        # shrinks messages but not enough can't loop forever.
        retry_count += 1
        _retry.restart_with_compressed_messages = False
        if _should_skip_model_call_for_reference_handoff(
            # Compression rebuilt the list (tail messages are fresh compaction copies), so the
            # pre-compression index of this turn's user message is stale. Re-anchor both index trackers: the
            # api_content stamp below, the loop's injection site, and the flush's persist-override row
            # (#48677) must all target the surviving dict, not a stale position. Exact-content match first
            # so a todo-snapshot user message appended after the tail can't steal the anchor.
            messages, user_message
        ):
            logger.info(
                "Skipping compressed-restart model call: reference-only "
                "handoff would be the sole active user turn (#80622)"
            )
            if not final_response:
                final_response = _HANDOFF_SKIP_FINAL_RESPONSE
            _turn_exit_reason = "compaction_handoff_not_actionable"
            return _verdict("break")
        # In-loop compression rebuilt `messages`; re-anchor the current-turn index
        # like the prologue, AFTER the handoff guard (it may re-append this turn's
        # ask). A stale anchor injects prefetch into a historical row.
        current_turn_user_idx = _reanchor(agent, messages, user_message)
        return _verdict("continue")

    if _retry.restart_with_rebuilt_messages:
        # A hop onto a route not yet tried this turn starts a fresh allowance: the failed
        # attempts on earlier routes must not starve the next one (t_5e3d611f, chiron fable
        # capped -> opus ended rebuilt_restart_limit_exceeded with opus never called). Routes
        # are finite and a repeat still counts, so a ping-pong stays bounded.
        _route = (getattr(agent, "provider", None), getattr(agent, "model", None),
                  getattr(agent, "base_url", None))
        if restart_routes is not None and _route not in restart_routes:
            restart_routes.add(_route)
            restart_count = 0
        restart_count += 1
        if restart_count > max_retries:
            # A stall/failure keeps re-escalating to the fallback chain: stop refunding the
            # iteration budget and re-issuing, or a runaway turn holds the turn lease
            # indefinitely (rebuilt restarts previously had no bound).
            _turn_exit_reason = "rebuilt_restart_limit_exceeded"
            logger.warning(
                "Rebuilt-message restart limit (%s) exceeded; ending turn instead of "
                "refunding the iteration budget indefinitely.",
                max_retries,
            )
            return _verdict("break")
        # A stall/failure escalated to the fallback chain: re-issue against the
        # active fallback provider, refunding budget/count for the stalled attempt.
        api_call_count -= 1
        agent.iteration_budget.refund()
        _retry.restart_with_rebuilt_messages = False
        # Failover shrank the compressor window: clear the preflight block so
        # preflight re-runs before the first fallback call (single consumer).
        _preflight_compression_blocked = False
        return _verdict("continue")

    if _retry.restart_with_length_continuation:
        # Boost the output budget per retry (shared ladder, see boosted_output_cap).
        agent._ephemeral_max_output_tokens = boosted_output_cap(
            agent, agent._requested_output_cap_from_api_kwargs(api_kwargs), length_continue_retries
        )
        return _verdict("continue")

    # All retries may exhaust with `response` still None; break out cleanly.
    if response is None:
        _turn_exit_reason = "all_retries_exhausted_no_response"
        agent._emit_diagnostic_status("❌ The model provider didn't answer after all retries. Send /retry, or switch models with /model.")
        agent._persist_session(messages, conversation_history)
        return _verdict("break")
    # A response arrived, so the turn is not stuck re-issuing a cancelled request: start
    # the refunding-restart bound over (restart_count = restarts since the last response).
    # Counting every mid-turn correction for the whole turn ended healthy interactive
    # turns on the (max_retries + 1)th message (#128000).
    restart_count = 0
    return _verdict("fallthrough")
