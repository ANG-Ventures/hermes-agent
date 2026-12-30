"""Per-turn setup for ``run_conversation`` (the turn prologue).

``build_turn_context`` runs the once-per-turn setup (stdio guard, sanitization, prompt
restore-or-build, session row, idle/preflight compaction via ``turn_context_compaction``,
pre_llm_call hook, prefetch, persistence), mutating ``agent`` as the loop expects, and
returns a ``TurnContext`` with only the locals the loop reads back.
``build_api_messages`` builds the wire copy for one API call."""

from __future__ import annotations

import logging
import sys
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from agent.confab_notice import is_metadata_only_tool_notice
from agent.conversation_compression import recover_rotated_compression_session
from agent.iteration_budget import IterationBudget
from agent.wire_projection import project_tool_calls
from agent.memory_context import build_memory_context_block, sanitize_context
from agent.memory_manager import group_capture_off
from agent.memory_provider import is_trivial_prompt
from session_rules.shared_turns import open_turn, shared_mark
from session_rules.turns import (
    PRE_LLM_BLOCK_WITHHELD_PROMPT, VOICE_ASIDE_DISPLAY_METADATA_KEY, drop_stale_api_content, flatten_message_text,
    message_uid_or_none, stamp_message_uid,
)
from session_rules.voice_transcripts import VOICE_TRANSCRIPT_METADATA_KEY
from agent.lsp.deferred import forward_to_agent as forward_lsp_verdicts
from agent.plugin_live_notes import pop_plugin_notices
from agent.skills_index_delta import stage_skills_index_note
from agent.stream_diag import turn_trace_mark
from agent.prompt_refresh import refresh_warm_prompt
from agent.review_signals import prior_counted_turns, tick_memory_nudge
from agent.prompt_cache_lifecycle.tier import maybe_upgrade_cache_tier
from agent.fork_ext.bridge_envelope import attach_identity
from agent.message_metadata import (
    PERSISTENCE_ONLY_MESSAGE_FIELDS, append_message, attach_author, begin_turn_token, recorded_route_note_prefix,
    stamp_message_timestamp, TYPED_ASK, stamp_typed_ask, typed_ask_fields, typed_ask_text, REQUEST_REASONING_TOKENS,
    stamped_reasoning_tokens, data_use_requirement, MERGED_TURN_PREFIX,
)
from agent.message_sanitization import is_interrupt_close_row, provider_owns_transcript
from agent.model_metadata import (
    estimate_messages_tokens_rough,
    estimate_native_anthropic_request_tokens_rough,
    estimate_request_tokens_rough,
)
from agent.route_identity import ROUTE_NOTE_DISPLAY_KIND
from agent.session_persistence import stamp_review_prompt
from agent.route_note_ingest import (
    relabel_replayed_user_content, relabel_route_note_content, relabel_route_note_text,
)
from agent.tool_dispatch_helpers import _degrade_prior_turn_multimodal_messages
from agent.turn_handoff import consume_handoff_context
from agent.image_token_cost import bind_image_token_cost
from tools.connectors.data_use import record_data_use
from agent.usage_anchor import anchored_context_tokens, restore_usage_anchor
from agent.turn_author import parse_turn_author, turn_is_shared

logger = logging.getLogger(__name__)


def _str_attr(agent: Any, name: str) -> str:
    """``getattr(agent, name, "") or ""`` — route facts read off partial agents/doubles."""
    return getattr(agent, name, "") or ""


def _preflight_request_tokens(
    agent: Any, messages: list[dict[str, Any]], system_prompt: str
) -> int:
    """Token estimate for automatic preflight compression: a valid provider usage anchor,
    else the checkpoint-pruned native wire payload, else the generic estimator."""
    anchored = anchored_context_tokens(messages, getattr(agent, "_usage_anchor", None))
    agent._request_pressure_anchored = anchored is not None
    if anchored is not None:
        return anchored
    return _preflight_rough_request_tokens(agent, messages, system_prompt)


def _preflight_request_tokens_split(
    agent: Any,
    messages: list[dict[str, Any]],
    system_prompt: str,
) -> tuple[int, int, Optional[int]]:
    """``(tokens, rough, anchored)`` for the preflight compaction trigger.

    ``tokens`` is exactly ``_preflight_request_tokens`` (anchored when valid,
    else rough). The trigger needs the two apart: the rough-estimator skew
    applies to ``rough`` only; an ``anchored`` figure is already real and is
    compared unscaled (t_bd01a34b: real x skew false-fired at 49%).
    """
    anchored = anchored_context_tokens(
        messages, getattr(agent, "_usage_anchor", None)
    )
    agent._request_pressure_anchored = anchored is not None
    rough = _preflight_rough_request_tokens(agent, messages, system_prompt)
    return (anchored if anchored is not None else rough), rough, anchored


def _preflight_rough_request_tokens(
    agent: Any,
    messages: list[dict[str, Any]],
    system_prompt: str,
) -> int:
    """Rough (heuristic) preflight estimate, ignoring the usage anchor."""
    tools = getattr(agent, "tools", None) or None
    try:
        from agent.codex_responses_adapter import estimate_native_responses_preflight_tokens

        native = estimate_native_responses_preflight_tokens(
            agent, messages, system_prompt=system_prompt or "", tools=tools
        )
        if isinstance(native, int) and not isinstance(native, bool) and native >= 0:
            return native
    except Exception:
        logger.debug(
            "native Responses preflight estimate unavailable; "
            "using generic transcript estimate",
            exc_info=True,
        )
    charge_stale_thinking = _agent_stale_thinking_on_wire(agent)
    estimate_messages = messages
    if charge_stale_thinking and getattr(agent, "api_mode", "") == "anthropic_messages":
        from agent.anthropic_thinking_policy import native_anthropic_preserves_prior_thinking

        if native_anthropic_preserves_prior_thinking(
            getattr(agent, "base_url", ""), getattr(agent, "model", "")
        ):
            from agent.anthropic_thinking_replay import apply_rejected_thinking_suppression

            # Preflight runs on canonical history, while the eventual request is a
            # filtered copy. Mirror suppression onto shallow message copies before
            # pricing the exact native replay carriers.
            estimate_messages = [
                dict(message) if isinstance(message, dict) else message
                for message in messages
            ]
            apply_rejected_thinking_suppression(agent, estimate_messages)
            return estimate_native_anthropic_request_tokens_rough(
                estimate_messages, system_prompt=system_prompt or "", tools=tools
            )
    return estimate_request_tokens_rough(
        estimate_messages, system_prompt=system_prompt or "", tools=tools,
        charge_stale_thinking=charge_stale_thinking,
    )


def _agent_stale_thinking_on_wire(agent: Any) -> bool:
    """Whether the active route replays stale thinking text; ``True`` (conservative full
    charge) when route facts are unavailable."""
    try:
        from agent.message_sanitization import stale_thinking_reaches_wire

        return stale_thinking_reaches_wire(
            *(_str_attr(agent, k) for k in ("api_mode", "provider", "model", "base_url")),
            requested_provider=_str_attr(agent, "requested_provider"),
        )
    except Exception:
        return True


def compose_multimodal_context_part(
    ext_prefetch_cache: str, plugin_user_context: str,
) -> Optional[str]:
    """The ephemeral context of one turn (memory prefetch + ``pre_llm_call``) as one text
    block; ``None`` when nothing is injected. The string sidecar appends it to ``content``;
    a multimodal (list) turn carries it as a durable text part (#71998)."""
    fenced = build_memory_context_block(ext_prefetch_cache) if ext_prefetch_cache else ""
    injections = [part for part in (fenced, plugin_user_context) if part]
    return relabel_route_note_text("\n\n".join(injections)) if injections else None


def compose_user_api_content(
    content: Any, ext_prefetch_cache: str, plugin_user_context: str
) -> Optional[str]:
    """Compose the API-bound content of the current turn's string user message.

    Single source for the ``api_content`` sidecar and the wire bytes so they never drift
    (what turn N sends is what turn N+1 replays). ``None`` when nothing is injected or the
    content is not a string (list content takes the text-part path)."""
    if not isinstance(content, str):
        return None
    injection = compose_multimodal_context_part(ext_prefetch_cache, plugin_user_context)
    return None if injection is None else content + "\n\n" + injection


# Roles whose ``api_content`` sidecar replaces ``content`` on replay. Tool rows
# carry one when the per-turn output budget replaced the result after the row
# was flushed (t_a17e2305).
_API_CONTENT_SIDECAR_ROLES = ("user", "assistant", "tool")


def _with_ephemeral_context(content: Any, ext_prefetch_cache: str, plugin_user_context: str) -> Any:
    """``content`` with the turn's ephemeral context appended (a text part for multimodal content)."""
    if isinstance(content, list) and (part := compose_multimodal_context_part(ext_prefetch_cache, plugin_user_context)):
        return [*content, {"type": "text", "text": part}]
    composed = compose_user_api_content(content, ext_prefetch_cache, plugin_user_context)
    return content if composed is None else composed


def substitute_api_content(api_msg: dict[str, Any]) -> Optional[str]:
    """Pop the ``api_content`` sidecar and substitute it into ``content`` (keeps the
    prompt-cache prefix byte-stable). Returns the popped sidecar, or ``None``."""
    sidecar = api_msg.pop("api_content", None)
    if isinstance(sidecar, str) and sidecar and api_msg.get("role") in _API_CONTENT_SIDECAR_ROLES:
        api_msg["content"] = sidecar  # sidecar-exempt: this IS the substitution
    return sidecar


def extract_api_content_sidecar(msg: Mapping[str, Any]) -> Optional[str]:
    """Extract the ``api_content`` sidecar; ``None`` when absent/non-string."""
    v = msg.get("api_content")
    return v if isinstance(v, str) else None


def _pop_turn_note(agent: Any, attr: str) -> str:
    """One-shot per-turn note: read and clear, so the system prompt stays byte-stable and a
    cached agent never replays a stale note."""
    note = getattr(agent, attr, "") or ""
    if hasattr(agent, attr):
        with suppress(Exception):
            setattr(agent, attr, "")
    return note if isinstance(note, str) else ""


def consume_gateway_turn_context_notes(agent: Any) -> str:
    """Pop the gateway's per-turn must-deliver notes."""
    return _pop_turn_note(agent, "_gateway_turn_context_notes")


def consume_surface_switch_note(agent: Any) -> str:
    """Pop the surface-switch note staged by the system-prompt restore (#104414); rides the same
    user-message channel as the gateway notes, behind the cached prefix."""
    return _pop_turn_note(agent, "_surface_switch_note")


def consume_skills_index_note(agent: Any) -> str:
    """Pop the skills-index delta staged by the system-prompt restore; same channel as above."""
    return _pop_turn_note(agent, "_skills_index_note")


def _stamp_typed_ask_once(agent: Any, turn_user_msg: dict) -> None:
    """Record the ask of a multimodal turn before injected context is appended to its parts: the
    persisted row flattens parts into one string, so ``previous_message`` reads the ask from here.
    Taken from the human-authored view of what the row will persist (a list persist override drops
    API-only parts; turn-start compaction may have wrapped the row or folded a todo snapshot onto it)."""
    from agent.context_compressor import user_originated_turn_view
    from agent.conversation_compression import _strip_stale_todo_snapshot
    from agent.session_persistence import durable_user_row_content

    content = turn_user_msg.get("content")
    if typed_ask_text(turn_user_msg) is not None or not isinstance(content, list):
        return
    persisted, _ = durable_user_row_content(agent, turn_user_msg, content, None)
    if (view := user_originated_turn_view({**turn_user_msg, "content": persisted})) is not None:  # sidecar-exempt: a view that is only read
        stamp_typed_ask(turn_user_msg, _memory_query_text(_strip_stale_todo_snapshot(view.get("content"))))


def append_notes_to_multimodal_content(content: Any, notes: Optional[str]) -> bool:
    """Append must-deliver notes as a durable text part on a multimodal (list) user
    message (the sidecar path returns ``None`` for non-string content)."""
    if not notes or not isinstance(content, list):
        return False
    with suppress(Exception):
        content.append({"type": "text", "text": notes})
        return True
    return False


# Cron sessions are never auto-titled: cron names its own session and its opener is a delivery hint.
# Subagent runs get a cheap ``Subagent: <goal>`` title instead of a model call (apply_subagent_title).
_UNTITLED_PLATFORMS = frozenset({"cron"})


def _maybe_title_session_at_turn_start(
    agent: Any, messages: list[Any], title_user_message: Optional[str] = None,
) -> None:
    """Kick off auto-titling for the session's first user message; never fatal."""
    session_db = getattr(agent, "_session_db", None)
    session_id = getattr(agent, "session_id", None)
    if not session_db or not session_id:
        return
    platform = str(getattr(agent, "platform", "") or "").lower()
    if platform in _UNTITLED_PLATFORMS:
        return
    from agent.oneshot_footprint import agent_is_oneshot
    if agent_is_oneshot(agent):  # nothing shows a one-shot's title, and the call is a second paid request
        return
    try:
        from agent.agent_init_session import agent_interface
        from agent.persistent_reasoning import is_persistent_config
        from session_rules.turns import flatten_message_text
        from agent.title_generator import apply_subagent_title, maybe_auto_title

        # Turn's user message as text; image-only turns yield "" and are skipped.
        user_text = ""
        title_preview = None
        for msg in reversed(messages or []):
            if isinstance(msg, dict) and msg.get("role") == "user":
                user_text = flatten_message_text(msg.get("content")).strip()
                metadata = msg.get("display_metadata")
                if isinstance(metadata, dict) and isinstance(metadata.get("title_preview"), str):
                    title_preview = metadata["title_preview"]
                break
        if title_user_message is not None:
            user_text = title_user_message.strip()
        if not user_text:
            return
        # The session row is created lazily; force it now or the title write matches
        # zero rows.
        if not getattr(agent, "_session_db_created", False):
            ensure = getattr(agent, "_ensure_db_session", None)
            if callable(ensure):
                ensure()
            if not getattr(agent, "_session_db_created", False):
                return
        persistence = agent_interface(agent)
        if platform == "subagent":
            apply_subagent_title(session_db, session_id, user_text, persistence=persistence)
            return
        # Snapshot runtime identity so the background titler can skip if the user
        # switches models before it fires.
        # ``session_id`` rides along so the background titler's OpenCode request carries the
        # same ``x-opencode-session`` affinity as the turn it belongs to (#112717).
        main_runtime = {
            k: getattr(agent, k, None)
            for k in ("model", "provider", "requested_provider", "base_url", "api_key", "api_mode", "session_id")
        }
        # See #19027.
        upgrade = maybe_auto_title(
            session_db,
            session_id,
            user_text,
            conversation_history=messages,
            failure_callback=(
                getattr(agent, "_title_failure_callback", None)
                or getattr(agent, "_emit_auxiliary_failure", None)
            ),
            main_runtime=main_runtime,
            title_callback=getattr(agent, "_on_session_title", None),
            runtime_validator=lambda: (
                getattr(agent, "model", None) == main_runtime["model"]
                and getattr(agent, "provider", None) == main_runtime["provider"]
            ),
            platform=getattr(agent, "platform", None),
            title_preview=title_preview,
            model_upgrade=not is_persistent_config(getattr(agent, "reasoning_config", None)),
            persistence=persistence,
        )
        # Unstarted = the title call would share a self-hosted endpoint with this turn's request
        # (#117296); ``finalize_turn`` starts it once the model has answered.
        if upgrade is not None and upgrade.ident is None:
            agent._deferred_title_upgrade = upgrade
    except Exception:
        logger.debug("Turn-start auto-title dispatch failed", exc_info=True)


def start_deferred_title_upgrade(agent: Any) -> None:
    """Fire the title upgrade ``_maybe_title_session_at_turn_start`` held back; no-op when none."""
    upgrade = getattr(agent, "_deferred_title_upgrade", None)
    if upgrade is None:
        return
    agent._deferred_title_upgrade = None
    from agent.title_generator import start_title_upgrade
    start_title_upgrade(upgrade)


def reanchor_current_turn_user_idx(
    messages: list[Any], user_message: Any, turn_uid: Any = None, session_id: Any = None,
) -> int:
    """Locate this turn's user message after compaction rebuilt ``messages``.

    With ``turn_uid`` (the ``message_uid`` the turn's user dict was staged with) the answer is identity only: the
    row holding that uid, whatever text a merge put around it, else -1. A text guess can pick an identical
    historical prompt or an older human row behind a merged notice (#140650), so a staged identity that is now gone
    (compaction summarized the row, a context engine dropped the uids) fails closed. With no staged identity
    (``turn_uid`` None) the text rule below runs, and every such use logs one line (t_b83a6cf7):

    Prefers the LAST user message whose content exactly matches this turn's text, else
    the last user-originated turn; compaction handoffs are never the fallback.
    Returns -1 when there is no user-originated message.

    Compression replaces list entries with fresh copies (and may append a todo-snapshot user message or a
    restored user turn AFTER the surviving copy of the current turn's message), so a pre-compression index
    is meaningless. Prefer the LAST user message whose content exactly matches this turn's text — the
    surviving copy in the common case — so the injection stamp and the #48677 persist override can't land on
    a todo-snapshot or historical row. Fall back to the last *user-originated* turn when no exact match
    survives (merge-summary-into-tail rewrites the content but the trackers still need a live anchor).
    Compaction handoffs must never become the fallback anchor (#80622) — they are reference-only
    scaffolding, not the active ask.
    """
    from session_rules.turns import STEER_DISPLAY_KIND, turn_row_index, user_originated_turn_view

    if isinstance(turn_uid, str) and turn_uid:
        return turn_row_index(messages, turn_uid)
    # E11: the live row carries the relabelled text; callers (API server, export) pass raw input.
    user_message = relabel_route_note_content(user_message)
    idx = fallback = -1
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if not (isinstance(msg, dict) and msg.get("role") == "user"):
            continue
        # A typed /steer row is a mid-turn correction, never this turn's opening
        # ask. When no exact match survives (e.g. alternation repair merged a
        # model_switch marker into the prompt row after a model change), the
        # fallback must not anchor on it or the #48677 persist override
        # overwrites the correction's content with the opening prompt (#132165).
        if msg.get("display_kind") == STEER_DISPLAY_KIND:
            continue
        # Typed synthetic current events keep their persistence anchor when raw
        # content is unchanged; not eligible for the human-only fallback below.
        if msg.get("content") == user_message:
            idx = i
            break
        live_view = user_originated_turn_view(msg)
        if live_view is None:
            continue
        if live_view.get("content") == user_message:
            idx = i
            break
        # Prefer a real human turn over a synthetic handoff / continuation marker
        # when the exact content was rewritten by merge-into-tail.
        if fallback < 0:
            fallback = i
    idx = idx if idx >= 0 else fallback
    logger.info("current turn user row: no identity match, text lookup gave %s (session=%s)", idx, session_id or "-")
    return idx


def _absorbed_current_ask(messages, index, agent) -> bool:
    """The survivor belongs to an earlier unanswered user, not the refused ask."""
    from session_rules.turns import ABSORBED_MESSAGE_UIDS, uid_list

    row = messages[index] if index < len(messages) else None
    return (isinstance(row, dict) and ABSORBED_MESSAGE_UIDS in row and agent is not None
            and agent._current_turn_message_uid in uid_list(row.get(ABSORBED_MESSAGE_UIDS)))


def history_before_current_turn(
    messages: Any, current_turn_user_idx: Any, fallback: Any = None, *, agent: Any = None,
) -> list[Any]:
    """The pre-turn boundary: the conversation history BEFORE the current turn's user row.

    Hands a refused turn's caller a CLEAN in-memory history (the refused request + its tool rounds
    dropped), robust to in-place compaction. The loop's ``conversation_history`` is the flush
    baseline, which in-place compaction rewrites into ``list(messages)`` — the WHOLE poisoned working
    set, including the current (refused) turn (#149708 review). ``messages`` is already the compacted
    working set and ``current_turn_user_idx`` the re-anchored index of this turn's user row, so the
    slice before it is the real clean prefix. When the index is unusable (no row proves the turn), the
    pre-turn history ``agent`` recorded at staging, before any projection; ``fallback`` only without it.
    """
    if (isinstance(messages, list) and isinstance(current_turn_user_idx, int)
            and 0 <= current_turn_user_idx <= len(messages)
            and not _absorbed_current_ask(messages, current_turn_user_idx, agent)):
        return list(messages[:current_turn_user_idx])
    if agent is not None and isinstance(agent._pre_turn_history, list):
        return list(agent._pre_turn_history)
    return list(fallback) if isinstance(fallback, list) else []


def refused_turn_boundary_row_id(messages: Any, current_turn_user_idx: Any, *, agent: Any = None) -> Optional[int]:
    """The durable row id that STARTED the current (refused) turn, or ``None``.

    The owner uses it to soft-delete the EXACT refused run from the transcript: the newest user turn
    is the wrong target when a mid-turn steer appended a newer user row, or the refused input was a
    hidden/internal row (#149708 review). Reads the committed row id of this turn's user message; when no
    row proves the turn, the staged row's own (recorded when the turn-start flush wrote it).
    """
    from agent.persisted_turn_receipt import committed_row_id
    if (isinstance(messages, list) and isinstance(current_turn_user_idx, int)
            and 0 <= current_turn_user_idx < len(messages)
            and not _absorbed_current_ask(messages, current_turn_user_idx, agent)):
        return committed_row_id(messages[current_turn_user_idx])
    staged = agent._current_turn_staged if agent is not None else None
    return committed_row_id(staged) if isinstance(staged, dict) else None


def export_current_turn_boundary(agent: Any, result: Any, user_message: Any) -> Any:
    """Stamp ``{turn_id, current_turn_user_idx}`` on a result envelope, proven against the
    exact ``result["messages"]`` projection it travels with.

    Hosts that settle their own transcript by index (hermes-webui) must never guess which
    row is the current user turn after this loop rewrote history (alternation repair,
    compaction, post-turn micro-compaction): a guessed index or a text match can relabel an
    identical historical prompt and claim its old answer as this turn's. So the producer
    exports the coordinate, computed on the final list, only when the addressed row is this
    turn's user message verbatim, or the row holding the turn's ``message_uid`` (identity proves a merged row
    too; ``current_turn_message_uid`` rides along so the store selects by it, never re-guessing by text).
    Otherwise the keys are omitted and hosts fail closed.

    A preflight-timeout envelope carries the prior history without this turn's row (#7100), so a
    repeated prompt would resolve to its historical copy: nothing is exported there.
    """
    if not isinstance(result, dict) or result.get("turn_exit_reason") == "context_compression_timeout":
        return result
    messages = result.get("messages")
    turn_id = str(getattr(agent, "_current_turn_id", "") or "")
    if not isinstance(messages, list) or not turn_id or user_message is None:
        return result
    from session_rules.turns import turn_row_index

    if isinstance(turn_uid := agent._current_turn_message_uid, str) and turn_uid:
        # Staged this turn: the uids ride even when the opening row is gone, so the store keeps this turn's output.
        result["current_turn_message_uid"] = turn_uid
        result["current_turn_message_uids"] = sorted(agent._current_turn_uids | {turn_uid})
        if (idx := turn_row_index(messages, turn_uid)) >= 0:
            result["turn_id"] = turn_id
            result["current_turn_user_idx"] = idx
        return result
    idx = reanchor_current_turn_user_idx(messages, user_message, None, getattr(agent, "session_id", None))
    if idx < 0 or idx >= len(messages):
        return result
    row = messages[idx]
    if not (isinstance(row, dict) and row.get("role") == "user"):
        return result
    from session_rules.turns import user_originated_turn_view

    user_message = relabel_route_note_content(user_message)  # E11: same canonical text as the row

    live_view = user_originated_turn_view(row)
    if row.get("content") != user_message and not (
        isinstance(live_view, dict) and live_view.get("content") == user_message
    ):
        return result  # rewritten (merge-into-tail) row: not a proven boundary
    result["turn_id"] = turn_id
    result["current_turn_user_idx"] = idx
    return result


def compression_made_progress(
    orig_len: int, new_len: int, orig_tokens: int, new_tokens: int
) -> bool:
    """``True`` if a compression pass materially reduced the request: fewer rows, or a
    >5% token cut with the same rows (same floor as the overflow-handler retry).

    Compression can succeed by summarising message contents — reducing the estimated request token count —
    without reducing the message row count. Treating row count as the sole progress signal false-positives
    on size-only wins and surfaces a misleading "Cannot compress further" failure even when post-compression
    tokens are well below the model context window. See issue #39548 for an observed case: 220 → 220
    messages, ~288k → ~183k tokens on a 1M-context model still triggered auto-reset.
    The token reduction must be *material* (>5%) to count as progress — the same floor the overflow-handler
    retry path uses (conversation_loop.py, 39550) — so a sub-5% wobble doesn't keep the multi-pass loop
    spinning. See #39550.
    """
    return new_len < orig_len or (orig_tokens > 0 and new_tokens < orig_tokens * 0.95)


class PreflightCompressionTimedOut(RuntimeError):
    """Raised when an oversized turn cannot safely finish preflight."""


def timed_out_request_fits_window(agent, request_tokens: int) -> bool:
    """True (and log the uncompressed send) when the estimated request fits the model window;
    an unknown window is not a fit."""
    from agent.conversation_compression import request_exceeds_model_window

    if request_exceeds_model_window(agent, request_tokens) is not False:
        return False
    logger.warning(
        "Compression timed out but the request (~%s tokens) fits the model window (%s); "
        "sending it uncompressed this turn",
        f"{request_tokens:,}", f"{agent.context_compressor.context_length:,}",
    )
    return True


def _fail_closed_after_preflight_timeout(agent, request_tokens: int) -> None:
    """Stop an oversized turn instead of sending its unchanged provider payload.
    Only a request the model cannot accept (above its context window, or of unknown fit) is stopped: a
    request that merely sits above the compression threshold is sent unchanged, exactly as the
    cooldown-blocked path sends it every turn — otherwise a slow summariser turns a session that still
    fits its window into a turn that can never run (#113646, #114594)."""
    from agent.conversation_compression import context_compression_timed_out

    if not context_compression_timed_out(agent):
        return
    if timed_out_request_fits_window(agent, request_tokens):
        return
    raise PreflightCompressionTimedOut(
        "Context compression timed out before it could commit while the request "
        f"was still approximately {request_tokens:,} tokens. The provider call "
        "was not sent. Run /compress and wait for it to finish, then retry."
    )


def _fail_closed_on_insufficient_progress(agent, request_tokens: int) -> None:
    """Stop an over-window turn the moment preflight proves it cannot shrink the session, with
    "start a new session" guidance, instead of sending a request the model cannot accept.

    ``_fail_closed_after_preflight_timeout`` only stops a turn whose compression wait timed out. A
    pass that ran and reclaimed nothing (or under 5%) on a request still above the model window used
    to fall through to the provider call: the provider rejected it, the overflow handler forced
    another compression pass, and each pass re-waited its budget while the UI sat blocked (#116472:
    ~356k tokens on a 131k window). Only a ``True`` verdict fails closed — an unknown window or a
    fitting request keeps the send-as-is behaviour — and a pass skipped by the summary-failure
    cooldown is a defer, not proof of incompressibility, so it keeps its typed cooldown result.
    """
    from agent.conversation_compression import compression_blocked_transiently, request_exceeds_model_window

    if request_exceeds_model_window(agent, request_tokens) is not True:
        return
    if compression_blocked_transiently(agent):
        return
    window = agent.context_compressor.context_length
    raise PreflightCompressionTimedOut(
        "Context compression could not bring this session under the model's context window "
        f"(~{request_tokens:,} tokens vs {window:,}). The provider call was not "
        "sent. Start a new session with /new; this session is too large to compress further."
    )


def _review_fork_first_request_pending(agent: Any) -> bool:
    """Whether a detached review fork has yet to send its first provider request: it
    replays the parent's FULL snapshot as a warm cache read, so compaction must wait
    for that first response. Dormant without the attribute."""
    return bool(
        getattr(agent, "_review_defer_compaction_before_first_response", False)
        and not getattr(agent, "_turn_received_provider_response", False)
    )


def _compression_warrants_another_preflight_pass(
    orig_tokens: int, new_tokens: int, threshold_tokens: int
) -> bool:
    """Another immediate summary only if still over threshold AND the previous pass cut
    tokens by >5%."""
    return new_tokens >= threshold_tokens and orig_tokens > 0 and new_tokens < orig_tokens * 0.95


def _should_run_preflight_estimate(
    messages: list[dict[str, Any]], protect_first_n: int, protect_last_n: int, threshold_tokens: int
) -> bool:
    """Cheap gate for the (expensive) full preflight estimate: message count exceeds the
    protected ranges OR a rough char-based estimate crosses the threshold (few-but-huge
    case). The estimator undercounts by design (omits system/tools) so one large base64
    image is not mistaken for ~250K tokens."""
    return (
        len(messages) > protect_first_n + protect_last_n + 1
        or estimate_messages_tokens_rough(messages) >= threshold_tokens
    )


def _should_idle_compact(
    *, enabled: bool, idle_after_seconds: int, idle_gap_seconds: float, tokens: int,
    floor_tokens: int, cooldown_active: bool, last_compaction_tokens: int = 0,
) -> bool:
    """Pure predicate: idle compaction fires after a wall-clock gap of
    ``idle_after_seconds`` (opt-in, <= 0 disables), independent of ``threshold_tokens``;
    never at/below ``floor_tokens`` or during a compression-failure cooldown.

    ``floor_tokens`` (``threshold_tokens × summary_target_ratio``) is a theoretical target a
    real pass routinely misses (system prompt, tool schemas and protected head/tail are
    incompressible), so a session compacted to above it would re-summarise on every idle
    resume without growing. ``last_compaction_tokens`` — what the previous pass actually
    produced (``ContextCompressor.last_compression_rough_tokens``, same rough shape as
    ``tokens``) — raises the floor to ``last + floor_tokens`` so the transcript must gain a
    floor's worth of NEW content first. ``0`` (nothing compacted yet / counter reset) keeps
    the original semantics exactly.

    A session that compacted to well above that target therefore stays above it forever, so every later idle
    resume re-runs a full summarisation over a transcript that has not grown — minutes of silently blocked
    prompt on a slow route, reclaiming nothing (#97239).
    """
    if not enabled or idle_after_seconds <= 0 or idle_gap_seconds < idle_after_seconds or cooldown_active:
        return False
    effective_floor = floor_tokens
    if last_compaction_tokens > 0:
        effective_floor = max(effective_floor, last_compaction_tokens + floor_tokens)
    return tokens > effective_floor


@dataclass
class TurnContext:
    """Values produced by the turn prologue and consumed by the turn loop."""

    user_message: str  # sanitized inbound message (surrogates stripped)
    original_user_message: Any  # clean text for transcripts / memory queries (no nudges)
    messages: list[dict[str, Any]]  # working list for this turn (loop appends to it)
    conversation_history: Optional[list[dict[str, Any]]]  # None after rotation
    active_system_prompt: Optional[str]  # may be rebuilt by compression
    effective_task_id: str
    turn_id: str
    current_turn_user_idx: int  # index of the current user turn within ``messages``
    should_review_memory: bool = False  # post-turn memory review should fire
    plugin_user_context: str = ""  # ``pre_llm_call`` context (appended to user message)
    plugin_block_message: str = ""  # ``pre_llm_call`` veto: the turn ends with this, no inference
    ext_prefetch_cache: str = ""  # external-memory prefetch, reused across iterations
    preflight_compression_blocked: bool = False  # immediate retry proved ineffective
    spoken_reply_note: str = ""  # this turn's spoken-reply note (also merged into plugin_user_context)


def _persist_under_lock(agent: Any, fn, failure_msg: str, pending_cli_message: Any) -> None:
    """Run ``fn`` under the session persist lock (when the agent has one), log-and-swallow
    failures, then drop staged CLI input — unless it is an unmarked handoff kept for a
    close retry (once ``_db_persisted`` the close path must not treat it as pre-worker
    UI input). Eager clearing keeps a preflight crash from leaking stale input."""
    try:
        lock = getattr(agent, "_session_persist_lock", None)
        if lock is None:
            fn()
        else:
            with lock:
                fn()
    except Exception:
        logger.warning(failure_msg, agent.session_id or "none", exc_info=True)
    finally:
        if not isinstance(pending_cli_message, dict) or pending_cli_message.get("_db_persisted"):
            agent._pending_cli_user_message = None


def _publish_runtime_main(agent: Any) -> None:
    """Tell auxiliary_client the live main provider/model for this turn (after primary
    restoration settled the runtime). Never raises: failure loses only the scope."""
    with suppress(Exception):
        from agent.auxiliary_client import set_runtime_main
        from agent.prompt_cache_scope import resolve_prompt_cache_scope_safe
        # Rotation-stable prompt-cache scope (lineage root), memoized per segment; a new
        # session uses the physical id until build_api_kwargs re-resolves.
        # Memoized per segment on the agent, so this is a DB walk at most once per segment — except a
        # brand-new session whose row lands later in turn setup (_ensure_db_session); that first turn falls
        # back to the physical id here and the first build_api_kwargs re-resolves. Stays valid through a
        # mid-turn compression rotation because the lineage root is by definition rotation-invariant
        # (#79017). Resolved with the never-raising variant OUTSIDE the argument list, so a resolution
        # failure can only lose the scope — never the whole runtime binding.
        _cache_scope = resolve_prompt_cache_scope_safe(agent) or ""
        set_runtime_main(
            _str_attr(agent, "provider"), _str_attr(agent, "model"),
            **{k: _str_attr(agent, k) for k in (
                "requested_provider", "base_url", "api_key", "api_mode", "auth_mode", "session_id"
            )},
            cache_scope=_cache_scope,
        )


def _publish_cron_auto_model(agent: Any) -> None:
    """Publish this agent's (provider, model) so cronjob(action="create") can
    resolve model="auto" to the creating agent's own model instead of leaving
    a new LLM cron unpinned (which inherits the runtime primary — often Opus —
    at fire time). The tool executor rebinds from this agent at dispatch,
    including when an asyncio task boundary did not inherit this context."""
    try:
        from tools.cronjob_tools import set_current_agent_model
        set_current_agent_model(
            getattr(agent, "provider", None), getattr(agent, "model", None)
        )
    except Exception:
        logger.debug("cron auto-model publish skipped", exc_info=True)


def _refresh_mcp_tools_between_turns(agent: Any) -> None:
    """Late-connecting MCP servers land in THIS turn's snapshot, before the first API
    call assembles ``tools=``. ``preserve_prefix`` keeps the tool array append-only so a
    flapping ``check_fn`` can't fork the cache."""
    try:
        # An authorization that committed after its connection card closed: same import-cost gate,
        # the module is loaded only in a process that ran a connection operation.
        if "tools.connectors.mcp" in sys.modules:
            from tools.connectors.mcp import adopt_late_connections
            adopt_late_connections(agent)
        # Import-cost gate: MCP tools are only registered by code that already imported
        # ``tools.mcp.manager``; not in sys.modules => nothing to do.
        if not getattr(agent, "_skip_mcp_refresh", False) and "tools.mcp.manager" in sys.modules:
            from hermes_cli.mcp_startup import turn_has_mcp_tools
            from agent.tool_snapshot import refresh_agent_mcp_tools
            if turn_has_mcp_tools(agent):
                refresh_agent_mcp_tools(agent, quiet_mode=True, preserve_prefix=True)
    except Exception:
        logger.debug("between-turns MCP tool refresh skipped", exc_info=True)


def _bind_turn_identity(
    agent: Any, task_id: Optional[str], stream_callback, persist_user_message: Any,
    persist_user_timestamp: Optional[float], persist_user_platform_id: Optional[str],
) -> tuple[str, str]:
    """Stage callback/persist overrides on the agent and bind this turn's task and turn
    ids. Returns ``(effective_task_id, turn_id)``."""
    agent._stream_callback = stream_callback  # picked up by _interruptible_api_call
    agent._persist_user_message_idx = agent._current_turn_message_uid = agent._current_turn_staged = None
    agent._current_turn_uids = set()  # every message_uid issued this turn (staged row, flushed output rows)
    agent._request_context_row = None  # the wire-only context row of a turn no row proves (build_api_messages)
    begin_turn_token(agent)  # rows this turn appends carry it; only those count as its output
    agent._turn_user_row = None
    agent._persist_user_message_override = persist_user_message
    agent._persist_user_message_timestamp = persist_user_timestamp
    agent._turn_user_at = None
    agent._persist_user_message_platform_id = persist_user_platform_id
    agent._blackbox_compaction = {"idle_compaction_fired": False}
    # Clear the route-change announce dedupe at the top of every turn.
    #
    # ``_last_fallback_announced`` de-dupes a re-entrant announce WITHIN one
    # failover episode (I5: announce once per episode). It was reset only inside
    # ``restore_primary_runtime`` — but that reset sits AFTER two early-returns
    # (``auto_recovery=False`` and the primary rate-limit cooldown), so a session
    # that fails over, gets cooldown-pinned, and re-fails-over to the SAME route
    # on a later turn kept the stale transition and SILENTLY SUPPRESSED the repeat
    # announce (the 2026-07-12 "model changed with no 🔄" report). A new turn is a
    # new episode by definition, so clear it unconditionally here — before the
    # restore path can early-return — so a genuinely new failover always announces.
    agent._last_fallback_announced = None
    # Quota verdicts are snapshot-derived and therefore turn-scoped. Cached
    # gateway agents must reconsider the configured chain each turn so a sub
    # whose five-hour window recovered is not permanently amputated.
    try:
        from agent.quota_registry_gate import reset_quota_gate_turn_state

        reset_quota_gate_turn_state(agent)
    except Exception:
        logger.debug("Could not reset quota-gate turn state", exc_info=True)
    # Unique task_id when not provided isolates VMs between tasks. Bound BEFORE
    # the primary restore: its recovery / restore_refused ledger rows read
    # ``_current_turn_id`` and belong to THIS turn (C7 k73).
    effective_task_id = task_id or str(uuid.uuid4())
    agent._current_task_id = effective_task_id
    agent._process_owner_task_ids = {*getattr(agent, "_process_owner_task_ids", ()), effective_task_id}
    turn_id = str(getattr(agent, "_relay_pending_turn_id", "") or "") or (
        f"{agent.session_id or 'session'}:{effective_task_id}:{uuid.uuid4().hex[:8]}"
    )
    agent._relay_pending_turn_id = None
    agent._current_turn_id = turn_id
    # Profile home this turn runs under (the multiplex gateway scopes it per
    # turn). A host that finalizes the turn from another context (shutdown
    # abandoning it) must write its ledger rows to the same profile.
    try:
        from hermes_constants import get_hermes_home

        agent._turn_home = (turn_id, str(get_hermes_home()))
    except Exception:
        agent._turn_home = None
    agent._current_api_request_id = ""
    # Tripwire: warn when this turn starts before the previous turn-end persist
    # (concurrent turns interleave transcript writes). Cleared in _persist_session.
    from agent.agent_runtime_helpers import note_turn_start
    note_turn_start(agent, turn_id)
    return effective_task_id, turn_id


# Per-turn agent state reset at turn start (retry counters, guardrail halt, file-mutation
# verifier). ``_turns_since_memory`` / ``_iters_since_skill`` are deliberately NOT reset.
_PER_TURN_RESET_STATE: tuple[tuple[str, Any], ...] = (
    ("_invalid_tool_retries", 0), ("_invalid_json_retries", 0), ("_malformed_args_recoveries", 0),
    ("_empty_content_retries", 0),
    ("_incomplete_scratchpad_retries", 0), ("_codex_incomplete_retries", 0),
    # Consecutive Codex reasoning-only (no answer, no tool call) responses, kept apart from
    # the aggregate incomplete count so a visible partial resets it (#67321).
    ("_codex_reasoning_only_streak", 0),
    ("_thinking_prefill_retries", 0), ("_post_tool_empty_retried", False), ("_handoff_echo_retried", False),
    ("_empty_response_retry_hint", None),
    ("_edge_page_fast_retry_used", False),
    ("_last_content_with_tools", None), ("_last_content_tools_all_housekeeping", False),
    ("_reused_response_text", None),
    ("_mute_post_response", False), ("_unicode_sanitization_passes", 0),
    ("_tool_guardrail_halt_decision", None),
    ("_harness_metrics_turn", None),
    ("_iteration_budget_warning_injected", False),
    ("_run_budget_wrapup_injected", False), ("_verification_stop_nudges", 0),
    ("_pre_verify_nudges", 0), ("_lsp_turn_end_notes", 0),
    # Cross-lane no-first-byte clock (agent/fallback_wall_budget.py, t_452c6ead).
    ("_wall_budget", None),
    # Models the relay pool said it cannot serve this turn (t_5188f4ed).
    ("_pool_exhausted_models", None),
    # Largest request a fallback lane rejected as too long this turn (t_5188f4ed).
    ("_context_rejected_tokens", 0),
    ("_finite_completion_rounds", 0), ("_finite_completion_timed_out", False), ("_finite_completion_deadline", None),
)


def take_turn_replay_row_timestamps(agent: Any) -> None:
    """Install the resumed-confirmation stored times staged for THIS turn (``_invoke_agent`` sets
    ``_pending_replay_row_timestamps``) and clear the stage, so a run that did not stage one never ages
    rows with another turn's map."""
    agent._replay_row_timestamps = getattr(agent, "_pending_replay_row_timestamps", None) or {}
    agent._pending_replay_row_timestamps = None


def _reset_per_turn_agent_state(agent: Any) -> None:
    """Reset retry counters, guardrails, iteration and run budgets at turn start."""
    for name, value in _PER_TURN_RESET_STATE:
        setattr(agent, name, value)
    agent._turn_file_mutation_paths = set()
    agent._tool_guardrails.reset_for_turn()
    _reset_consol = getattr(agent._memory_store, "reset_consolidation_failures", None)
    if callable(_reset_consol):
        _reset_consol()
    # Expiry clock for build_api_messages: admission time (not the input's platform-event
    # stamp, which can predate admission by minutes), frozen so every request this turn
    # sends identical bytes. Distinct from note_turn_start's _inflight_turn_started, a
    # tripwire slot cleared at persist.
    agent._current_turn_timestamp = time.time()
    take_turn_replay_row_timestamps(agent)

    # Pre-turn connection health check: clean up dead TCP connections.
    if agent.api_mode != "anthropic_messages":
        with suppress(Exception):
            if agent._cleanup_dead_connections():
                agent._emit_diagnostic_status(
                    "🔌 Detected stale connections from a previous provider "
                    "issue — cleaned up automatically. Proceeding with fresh "
                    "connection."
                )
    # A stale streak against a local server that has since recovered must not fail this turn on arrival.
    with suppress(Exception):
        from agent.chat_completion_local import retry_recovered_local_server
        retry_recovered_local_server(agent)
    # Replay compression warning through status_callback for gateway platforms.
    if agent._compression_warning:
        agent._replay_compression_warning()
        agent._compression_warning = None  # send once
    from agent.status_output import deliver_kept_startup_notices
    deliver_kept_startup_notices(agent)
    if getattr(agent, "_pending_startup_notices", None) or getattr(agent, "_pending_startup_prints", None):
        # gateway: init ran before this turn's callbacks / viewer print sink
        agent._replay_startup_warnings()

    agent.iteration_budget = IterationBudget(agent.max_iterations)
    # Wall-clock run budget: stamped only when configured (one wrap-up notice per run).
    agent._run_budget_started_at = (
        time.time() if getattr(agent, "run_budget_seconds", None) else None
    )
    # Reset the streaming context / think scrubbers at the top of each turn.
    for name in ("_stream_context_scrubber", "_stream_think_scrubber", "_stream_handoff_hold"):
        scrubber = getattr(agent, name, None)
        if scrubber is not None:
            scrubber.reset()


# Key on a staged user dict whose content is stored relabelled: the raw turn text it stands for
# (adoption identity; popped at staging, leading underscore keeps it off the wire).
STAGED_TURN_RAW_KEY = "_staged_turn_raw_content"


def _rewrite_relabelled_staged_row(agent: Any, staged: dict[str, Any], content: Any) -> None:
    """E11: a row written before the relabel (the TUI submit row) holds the raw ``[Route note:``.
    The flush skips a ``_DB_PERSISTED_MARKER`` dict, so rewrite the stored row to the relabelled
    text here, or a resume replays the forged marker as harness text.

    A rewrite that still fails after a bounded retry (the setter already waits out the busy timeout)
    is handed to the normal flush as a pending rewrite: it retries the row in place, and appends the
    relabelled text only when a read proves the row gone or the flush bound runs out. A row that is
    already proven gone, or that belongs to a session this turn rotated away from, is appended by the
    flush. The live and durable rows never diverge silently."""
    from agent.agent_init_session import agent_interface
    from agent.context_compressor import _DB_PERSISTED_MARKER
    from agent.message_metadata import DB_ROW_SNAPSHOT, PENDING_USER_CONTENT_REWRITE
    from agent.session_persistence import _persist_lock
    from session_rules.turns import _durable_content

    _row_id, _db = staged.get("_row_id"), getattr(agent, "_session_db", None)
    if not staged.get(_DB_PERSISTED_MARKER) or _db is None or not isinstance(_row_id, int):
        return
    _store = agent_interface(agent)
    _db = _store.messages if _store is not None else _db
    # The submit row records the session it was written under (a rotation may have moved off it).
    session_id = staged.get("_submit_row_session_id") or agent.session_id
    with _persist_lock(agent):
        gone = False
        for attempt in range(2):
            try:
                # An in-place compaction may have re-sequenced the row under a new id (#123675).
                active_id = _db.resolve_active_row_id(session_id, _row_id)
                if active_id is None:
                    gone = True
                    break
                if _db.set_user_message_content(session_id, active_id, _durable_content(content)):
                    staged["_row_id"] = active_id
                    return
            except Exception:
                logger.warning("route-note relabel of staged user row failed for session=%s (attempt %d)",
                               session_id or "none", attempt + 1, exc_info=True)
        if gone or session_id != agent.session_id:
            for key in (_DB_PERSISTED_MARKER, DB_ROW_SNAPSHOT, "_row_id"):
                staged.pop(key, None)
        else:
            staged[PENDING_USER_CONTENT_REWRITE] = (session_id, _durable_content(content))


# A cached agent can serve unrelated turns. Bind the producer only around its call,
# and only for that agent (a nested child has its own producer).
_input_origin: ContextVar = ContextVar("input_origin", default=None)


@contextmanager
def input_origin(agent, origin, parts=None):
    """*parts*: who wrote which part of an input joined from several messages, which then has no one *origin*."""
    token = _input_origin.set((agent, origin, parts))
    try:
        yield
    finally:
        _input_origin.reset(token)


def _stage_turn_user_message(
    agent: Any, user_message: Any, persist_user_message: Any,
    persist_user_timestamp: Optional[float], persist_user_platform_id: Optional[str],
    persist_user_display_kind: Optional[str],
    persist_user_display_metadata: Optional[dict[str, Any]],
    raw_persist_content: Any = None,
) -> tuple[dict[str, Any], Any]:
    """Build this turn's user dict, reusing CLI-staged input only when its clean text
    matches this turn (a stale handoff must not replace later input; voice turns
    compare the clean override). Returns ``(user_msg, pending_cli_message)``.
    ``raw_persist_content`` is this turn's persist text BEFORE the E11 relabel: identity is
    matched on the raw form (the relabel maps two different submits to one text)."""
    pending_cli_message = getattr(agent, "_pending_cli_user_message", None)
    expected_persist_content = (
        persist_user_message if persist_user_message is not None else user_message
    )
    raw_expected = raw_persist_content if raw_persist_content is not None else expected_persist_content
    if (
        isinstance(pending_cli_message, dict)
        # A dict whose stored content is already relabelled (the TUI submit row) carries the raw
        # turn text it stands for; any other staged dict holds the raw text as its content.
        and pending_cli_message.pop(STAGED_TURN_RAW_KEY, pending_cli_message.get("content")) == raw_expected
    ):
        user_msg = pending_cli_message
        if user_msg.get("content") != expected_persist_content:
            _rewrite_relabelled_staged_row(agent, user_msg, expected_persist_content)
        # CLI-staged value is the clean text; restore the API-facing variant (e.g. voice
        # prefix) on the same dict, keeping any close-path durable marker.
        user_msg["content"] = user_message  # sidecar-exempt: user row, stamped later this turn
    else:
        user_msg = {"role": "user", "content": user_message}
        if isinstance(pending_cli_message, dict):
            agent._pending_cli_user_message = None
    # pre_llm_call and turn-start compress() see this dict before the first flush writes its row; the
    # flush writes the dict's uid, so mint it now (a staged dict keeps the uid it already carries).
    agent._issued_turn_user_uid = (
        (getattr(agent, "session_id", None), stamp_message_uid(user_msg)) if message_uid_or_none(user_msg) is None else None)
    # This turn's identity: every current-turn lookup (re-anchor, export, persist override) selects by it.
    agent._current_turn_message_uid, agent._current_turn_staged = message_uid_or_none(user_msg), user_msg
    agent._current_turn_uids = {agent._current_turn_message_uid}  # staged once per turn, right after the reset
    # CLI input is stamped when staged; gateway input may carry the platform event
    # time. Preserve either value and cover any legacy unstamped handoff.
    stamp_message_timestamp(user_msg, timestamp=persist_user_timestamp)
    stamp_review_prompt(agent, user_msg)  # before the turn-start flush stores the row
    bound, parts = _input_origin.get(), None
    if bound and bound[0] is agent:
        origin, parts = bound[1:]
    else:
        origin = {"subagent": "branch_task", "cron": "cron", "api_server": "client"}.get(_str_attr(agent, "platform"))
    if origin and user_msg is not pending_cli_message:
        from session_rules.origin import stamp
        stamp(user_msg, origin)
    # Synthesized turns stamp their transcript type so the crash persist writes a typed row (never sent to the model).
    if persist_user_display_kind:
        user_msg["display_kind"] = persist_user_display_kind
    if persist_user_display_metadata:
        user_msg["display_metadata"] = persist_user_display_metadata
    from agent.session_persistence import stage_input_parts
    stage_input_parts(agent, user_msg, parts if user_msg is not pending_cli_message else None)
    # The platform message id survives the turn-start flush; restart drain-window
    # recovery dedups via ``has_platform_message_id`` against this row.
    if persist_user_platform_id is not None:
        user_msg["platform_message_id"] = persist_user_platform_id
    from agent.voice_turn_route import take_voice_aside
    if mode := take_voice_aside(agent, expected_persist_content):
        _mark_spoken_aside_turn(agent, user_msg, expected_persist_content, mode)
    return user_msg, pending_cli_message


def _mark_spoken_aside_turn(agent: Any, user_msg: dict[str, Any], durable_content: Any, mode: str) -> None:
    """This turn is words said aloud to a voice chat (its surface said so, or it is the asides a voice
    turn ended before taking): ``voice_turn_note`` frames it for *mode*, a chained one's reply is spoken,
    and its row carries ``VOICE_ASIDE_DISPLAY_METADATA_KEY`` so the client keeps speaking the voice turn
    it continues. A row the surface already wrote at submit (``_row_id``) is flagged in place."""
    from agent.voice_turn_route import VOICE_ASIDE_MODES
    agent._voice_aside_turn = mode
    if VOICE_ASIDE_MODES[mode].spoken_reply:
        agent._spoken_reply_pending = True
    metadata = user_msg.get("display_metadata")
    user_msg["display_metadata"] = {
        **(metadata if isinstance(metadata, dict) else {}), VOICE_ASIDE_DISPLAY_METADATA_KEY: True}
    row_id = user_msg.get("_row_id")
    if getattr(agent, "_session_db", None) is None or not isinstance(row_id, int):
        return
    from agent.agent_init_session import agent_interface
    store = agent_interface(agent)
    row_session_id = user_msg.get("_submit_row_session_id") or agent.session_id
    flag = {VOICE_ASIDE_DISPLAY_METADATA_KEY: True}
    try:
        if store is not None:
            store.messages.set_user_message_content(row_session_id, row_id, durable_content, display_metadata=flag)
        else:
            agent._session_db.set_user_message_content(row_session_id, row_id, durable_content, flag)
    except Exception:
        logger.warning("voice-aside row flag failed for session=%s", agent.session_id or "none", exc_info=True)


def _hydrate_from_history(agent: Any, conversation_history: Optional[list[Any]]) -> None:
    """Hydrate process-local state from persisted history on the first resumed turn."""
    if not conversation_history:
        return
    if not agent._todo_store.has_items():
        agent._hydrate_todo_store(conversation_history)
    # A live native checkpoint arms this latch while its response is captured.  A
    # restarted agent must recover the same one-response deferral before turn-start
    # compression can rewrite the restored opaque checkpoint.  Reuse the adapter's
    # exact route/issuer/replay filtering and tolerate plugin compressors without the
    # optional hook.
    if agent._user_turn_count == 0:
        # A fresh process has no in-memory anchor; the persisted one is honored only while the
        # restored transcript still carries the priced prefix (see agent/usage_anchor.py).
        restore_usage_anchor(agent, conversation_history)
        note_checkpoint = getattr(
            getattr(agent, "context_compressor", None),
            "note_native_compaction_checkpoint",
            None,
        )
        if callable(note_checkpoint):
            try:
                from agent.codex_responses_adapter import (
                    has_replayable_native_compaction_checkpoint,
                )

                if has_replayable_native_compaction_checkpoint(
                    agent, conversation_history
                ):
                    note_checkpoint()
                    # Restored usage can describe the input that produced this
                    # checkpoint rather than its compacted replay.
                    from agent.usage_anchor import set_usage_anchor

                    set_usage_anchor(agent, None)
            except Exception:
                logger.debug(
                    "restored native checkpoint hydration skipped", exc_info=True
                )
        # Hydrate per-session nudge counters from persisted history.
        prior_user_turns = sum(1 for m in conversation_history if m.get("role") == "user")
        if prior_user_turns > 0:
            agent._user_turn_count = prior_user_turns
            if agent._memory_nudge_interval > 0 and agent._turns_since_memory == 0:
                agent._turns_since_memory = prior_counted_turns(conversation_history) % agent._memory_nudge_interval


def _emit_reaction(agent: Any, original_user_message: Any, display_kind: Optional[str] = None) -> None:
    """Cosmetic side-signal: detect an affection reaction so the host can play hearts.
    Token-free, never touches the conversation, never fatal. Only words the user typed
    count: a hidden prompt or an expanded skill body is app/skill text, not affection."""
    reaction_callback = getattr(agent, "reaction_callback", None)
    if reaction_callback is None or display_kind == "hidden":
        return
    with suppress(Exception):
        from agent.reactions import detect_reaction
        from session_rules.turns import describe_skill_invocation

        if describe_skill_invocation(original_user_message) is not None:
            return

        kind = detect_reaction(original_user_message)
        if kind:
            reaction_callback(kind)


def _ensure_session_row(agent: Any, pending_cli_message: Any) -> None:
    """Create the DB row now (system prompt populated => non-NULL) and BEFORE preflight
    compression: compaction/rotation INSERTs reference this row under PRAGMA
    foreign_keys=ON. Idempotent; the user-turn crash persist runs later."""
    _persist_under_lock(
        agent, agent._ensure_db_session,
        "Turn-start session row creation failed for session=%s", pending_cli_message,
    )


# ``turn_exit_reason`` of a turn a ``pre_llm_call`` hook vetoed before any inference request, and
# the stored ``content`` of the vetoed user row (what the user typed is display-only metadata).
PRE_LLM_BLOCK_EXIT_REASON = "blocked_by_plugin_pre_llm_call"


def _withhold_blocked_prompt(agent: Any, turn_user_msg: dict[str, Any], typed: Any) -> None:
    """Store a vetoed prompt as the withheld placeholder. ``content`` is what compaction,
    session_search, memory providers and background review read, so the placeholder is the row's
    content (and the persist override, so no flush restores the typed text); what the user typed is
    kept only in ``display_metadata`` for transcript views. A row another writer materialized first
    (the TUI/Desktop submit-time row) is rewritten in place under the persist lock. A row merged with
    an earlier compaction handoff keeps the handoff and an unanswered earlier message merged into the
    row keeps its text; only this turn's ask becomes the placeholder."""
    from agent.context_compressor import COMPRESSED_SUMMARY_METADATA_KEY
    from session_rules.turns import _handoff_only_content, _durable_content
    from agent.message_metadata import WITHHELD_PROMPT
    from agent.session_persistence import _content_with_turn_override, _persist_lock, _turn_override
    from session_rules.turns import MERGED_TURN_SPANS

    content, spans = turn_user_msg.get("content"), None
    if turn_user_msg.get(COMPRESSED_SUMMARY_METADATA_KEY):
        handoff = flatten_message_text(_handoff_only_content(content)).strip()
        withheld = f"{handoff}\n\n{PRE_LLM_BLOCK_WITHHELD_PROMPT}" if handoff else PRE_LLM_BLOCK_WITHHELD_PROMPT
    else:
        turn_uid = agent._current_turn_message_uid
        typed = _content_with_turn_override(turn_user_msg, content, typed, turn_uid)
        withheld, spans = _turn_override(turn_user_msg, content, PRE_LLM_BLOCK_WITHHELD_PROMPT, turn_uid)
    metadata = turn_user_msg.get("display_metadata")
    metadata = {**(metadata if isinstance(metadata, dict) else {}), WITHHELD_PROMPT: str(_durable_content(typed) or "")}
    # The vetoed text never reaches providers: the typed-ask stamp goes from the dict and (a null merges
    # as a delete) from the row.
    metadata.pop(TYPED_ASK, None)
    agent._persist_user_message_override = PRE_LLM_BLOCK_WITHHELD_PROMPT
    with _persist_lock(agent):
        turn_user_msg["content"] = withheld
        turn_user_msg.pop("api_content", None)
        if spans is None:
            turn_user_msg.pop(MERGED_TURN_SPANS, None)
        else:
            turn_user_msg[MERGED_TURN_SPANS] = spans
        turn_user_msg["display_metadata"] = metadata
        _db = getattr(agent, "_session_db", None)
        _row_id = turn_user_msg.get("_row_id")
        if _db is None or not isinstance(_row_id, int):
            return
        from agent.agent_init_session import agent_interface
        _store = agent_interface(agent)
        # A submit-time row is addressed under the session that wrote it (a rotation may follow).
        _row_session_id = turn_user_msg.get("_submit_row_session_id") or agent.session_id
        try:
            if _store is not None:
                _store.messages.set_user_message_content(_row_session_id, _row_id, withheld,
                                                         display_metadata={**metadata, TYPED_ASK: None})
            else:
                _db.set_user_message_content(_row_session_id, _row_id, withheld, {**metadata, TYPED_ASK: None})
        except Exception:
            logger.warning("withheld-prompt rewrite failed for session=%s", agent.session_id or "none", exc_info=True)


def _collect_pre_llm_call_context(
    agent: Any, *, effective_task_id: str, turn_id: str, original_user_message: Any,
    messages: list[Any], conversation_history: Optional[list[Any]], blocks: Optional[list[str]] = None,
) -> str:
    """Run ``pre_llm_call`` plugins; their context is injected into the user message
    (never the system prompt). Oversized per-hook context is spilled to disk so a
    runaway plugin can't inflate every subsequent turn's prompt. Each
    ``{"action": "block", "message": ...}`` veto is appended to ``blocks`` (#57364); one
    without a message is ignored, as for ``pre_tool_call``."""
    if getattr(agent, "_persist_disabled", False):
        return ""
    try:
        from hermes_cli.lifecycle import invoke_hook as _invoke_hook
        from agent.turn_observer_lifecycle import mark_turn_started
        platform = getattr(agent, "platform", None) or ""
        mark_turn_started(
            agent, session_id=agent.session_id, task_id=effective_task_id, turn_id=turn_id,
            model=agent.model, platform=platform,
        )
        _pre_results = _invoke_hook(
            "pre_llm_call",
            session_id=agent.session_id,
            task_id=effective_task_id,
            turn_id=turn_id,
            user_message=original_user_message,
            conversation_history=list(messages),
            is_first_turn=(not bool(conversation_history)),
            model=agent.model,
            platform=platform,
            parent_session_id=getattr(agent, "_parent_session_id", None) or "",
            sender_id=getattr(agent, "_user_id", None) or "",
        )
        try:
            # Spill oversized per-hook context to disk so a runaway plugin can't inflate every subsequent
            # turn's prompt. Ported from openai/codex PR #21069 ("Spill large hook outputs from context").
            from agent.hook_output_spill import (
                get_spill_config as _spill_cfg, spill_if_oversized as _spill_if_oversized
            )
            _spill_config_cached = _spill_cfg()
        except Exception:
            _spill_if_oversized = None  # type: ignore[assignment]
            _spill_config_cached = None
        _ctx_parts: list[str] = []
        for r in _pre_results:
            if isinstance(r, dict) and r.get("action") == "block":
                _msg = r.get("message")
                if blocks is not None and isinstance(_msg, str) and _msg.strip():
                    blocks.append(_msg.strip())
                continue
            if isinstance(r, dict) and r.get("context"):
                _piece = str(r["context"])
            elif isinstance(r, str) and r.strip():
                _piece = r
            else:
                continue
            if _spill_if_oversized is not None:
                try:
                    _piece = _spill_if_oversized(
                        _piece, session_id=agent.session_id, source="plugin hook",
                        config=_spill_config_cached,
                    )
                except Exception as _spill_exc:
                    logger.warning("hook context spill failed: %s", _spill_exc)
            _ctx_parts.append(_piece)
        return "\n\n".join(_ctx_parts)
    except Exception as exc:
        logger.warning("pre_llm_call hook failed: %s", exc)
    return ""


def _prompt_may_be_vetoed(agent: Any) -> bool:
    """Whether a registered ``pre_llm_call`` hook could still veto this turn's prompt (the hooks do not
    run for a ``_persist_disabled`` agent). Unknown counts as yes."""
    if getattr(agent, "_persist_disabled", False):
        return False
    try:
        from hermes_cli.plugins import has_hook
        return bool(has_hook("pre_llm_call"))
    except Exception:
        logger.debug("pre_llm_call hook lookup failed", exc_info=True)
        return True


def _merge_gateway_notes(
    agent: Any, messages: list[Any], current_turn_user_idx: int, plugin_user_context: str, spoken_note: str
) -> str:
    """Must-deliver per-turn notes ride the user-message injection channel (one-shot) so the
    ephemeral system prompt stays byte-stable: the spoken-turn note, the gateway's staged notes, plugin go-live notices no
    tool result carried, then the surface-switch correction. Multimodal (list) content can't take the
    string sidecar — append a durable text part instead."""
    forward_lsp_verdicts(agent)  # late LSP verdicts on last turn's edits ride the plugin-notice queue
    _turn_notes = "\n\n".join(
        part for part in (spoken_note, consume_gateway_turn_context_notes(agent), pop_plugin_notices(agent),
                          consume_surface_switch_note(agent),
                          consume_skills_index_note(agent)) if part
    )
    if not _turn_notes:
        return plugin_user_context
    _gw_turn_content = (
        messages[current_turn_user_idx].get("content")
        if 0 <= current_turn_user_idx < len(messages)
        and isinstance(messages[current_turn_user_idx], dict)
        else None
    )
    if isinstance(_gw_turn_content, list):
        _stamp_typed_ask_once(agent, messages[current_turn_user_idx])
        append_notes_to_multimodal_content(_gw_turn_content, _turn_notes)
        return plugin_user_context
    return (
        plugin_user_context + "\n\n" + _turn_notes if plugin_user_context else _turn_notes
    )


def _merge_skill_hints(
    agent: Any, messages: list[Any], current_turn_user_idx: int, original_user_message: Any,
    plugin_user_context: str,
) -> str:
    """Optional skill hints (``skills.suggestions.enabled``): up to three skills the shared
    skill_search ranker matches to THIS incoming message, once per user turn. Rides the
    user-message sidecar like plugin context, so the saved user text, the system prompt and
    every earlier row stay byte-identical, and tool-loop calls of the same turn replay the
    same bytes. Nothing is loaded. Only when skill_view is one of this agent's tools (so
    worker / delegate / cron toolset restrictions apply unchanged) and only for string
    content (a list would take a durable text part). A skill hinted earlier in the session
    is not hinted again. Fail-open: any error means no hint."""
    if getattr(agent, "_skill_hint_usage", None) is not None:
        agent._skill_hint_usage = None  # never report the previous turn's numbers
    try:
        from tools.skill_search import build_skill_hints, previously_hinted, suggestions_enabled
        if not suggestions_enabled():
            return plugin_user_context
    except Exception:
        return plugin_user_context
    agent._skill_hint_usage = None
    if "skill_view" not in (getattr(agent, "valid_tool_names", None) or ()):
        return plugin_user_context
    turn_msg = messages[current_turn_user_idx] if 0 <= current_turn_user_idx < len(messages) else None
    if (not isinstance(turn_msg, dict) or not isinstance(turn_msg.get("content"), str)
            or not isinstance(original_user_message, str) or not original_user_message.strip()):
        return plugin_user_context
    import time as _time
    started = _time.perf_counter()
    try:
        # Keyed by session: a CLI /new keeps the agent object but starts a new session.
        session = getattr(agent, "session_id", None)
        held = getattr(agent, "_skill_hints_offered", None)
        if not (isinstance(held, tuple) and len(held) == 2 and held[0] == session
                and isinstance(held[1], set)):
            held = (session, set())
            agent._skill_hints_offered = held
        offered = held[1]
        offered |= previously_hinted(
            m.get("api_content") for m in messages[:current_turn_user_idx]
            if isinstance(m, dict) and m.get("role") == "user")
        hint_text, names = build_skill_hints(original_user_message, exclude=offered)
        offered.update(names)
    except Exception:
        logger.debug("skill hints skipped", exc_info=True)
        from tools.skill_search import _bump
        _bump(hint_errors=1)
        return plugin_user_context
    elapsed_ms = (_time.perf_counter() - started) * 1000
    agent._skill_hint_usage = {
        "skill_hints": len(names), "skill_hint_chars": len(hint_text),
        "skill_hint_ms": round(elapsed_ms, 2)}
    from tools.skill_search import _bump
    _bump(hint_turns=1, hints_offered=len(names), hint_chars_total=len(hint_text),
          hint_ms_total=elapsed_ms)
    if not hint_text:
        return plugin_user_context
    return plugin_user_context + "\n\n" + hint_text if plugin_user_context else hint_text


def _merge_turn_handoff_context(
    agent: Any, messages: list[Any], current_turn_user_idx: int, plugin_user_context: str
) -> str:
    """A prior turn cut by an unrecoverable provider failure left a durable
    handoff (tool calls issued, their results, half-written text, open
    todos). Inject it on this turn and consume it, so the user does not
    reconstruct the cut turn from chat scrollback. Rides the same
    user-message injection channel as plugin/gateway context so the
    ephemeral system prompt stays byte-stable. See agent.turn_handoff."""
    _turn_handoff_context = consume_handoff_context(agent)
    if not _turn_handoff_context:
        return plugin_user_context
    _hc_turn_content = (
        messages[current_turn_user_idx].get("content")
        if 0 <= current_turn_user_idx < len(messages)
        and isinstance(messages[current_turn_user_idx], dict)
        else None
    )
    if isinstance(_hc_turn_content, list):
        append_notes_to_multimodal_content(_hc_turn_content, _turn_handoff_context)
        return plugin_user_context
    return (
        plugin_user_context + "\n\n" + _turn_handoff_context
        if plugin_user_context
        else _turn_handoff_context
    )


def _bind_interrupt_scope(agent: Any, ra) -> None:
    """Record the execution thread so interrupt()/clear_interrupt() scope the tool-level
    signal to THIS agent's thread; clear stale state, preserving a pending interrupt."""
    agent._execution_thread_id = threading.current_thread().ident
    ra()._set_interrupt(False, agent._execution_thread_id)
    if agent._interrupt_requested:
        ra()._set_interrupt(
            True, agent._execution_thread_id, reason=getattr(agent, "_tool_interrupt_reason", None)
        )
    else:
        agent._interrupt_message = None
        agent._tool_interrupt_reason = None
    agent._interrupt_thread_signal_pending = False


def _memory_query_text(original_user_message: Any) -> str:
    """Semantic text of the turn for memory queries: a multimodal (list) turn carries its text
    in parts, so keying off ``isinstance(str)`` collapsed it to ``""`` and ``is_trivial_prompt``
    skipped prefetch entirely. An image-only turn still flattens to ``""`` (trivial)."""
    if isinstance(original_user_message, (str, list)):
        return flatten_message_text(original_user_message)
    return ""


def _previous_user_message_text(conversation_history: Optional[list[Any]]) -> str:
    """Semantic text of the last real user message in the history a turn starts from (``""`` on a first turn).
    The contract providers see is ``MemoryProvider.on_turn_start``; this is how the value is found.

    Read before the turn appends its own message or turn-start compaction rebinds the history: in-place
    compaction hands back a list that already ends in this turn's message, and rotation hands back none.
    Remove gateway timestamps before checking the merge boundary. A snapshot that absorbed a later
    request is no longer pure scaffolding. A /steer row is matched by
    its marker (replay drops its type). A compaction carrier yields the ask it wraps; an image-only turn ends
    the search with ``""``. A multimodal turn's injected context sits in its parts, so its ask is read from
    the ``TYPED_ASK`` stamp; an older row without one has only the memory fence stripped."""
    from agent.context_compressor import user_originated_turn_view
    from agent.conversation_compression_scaffolding import is_user_role_scaffolding, without_merged_todo_snapshot
    from agent.prompt_builder import STEER_MARKER_OPEN
    from gateway.message_timestamps import strip_leading_message_timestamps

    for message in reversed(conversation_history or []):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str) and (clean := strip_leading_message_timestamps(content)[0]) != content:
            message = {**message, "content": clean}
            # Stripping the timestamp also consumes leading whitespace from the first request.
            if isinstance(prefix := message.get(MERGED_TURN_PREFIX), str):
                message[MERGED_TURN_PREFIX] = strip_leading_message_timestamps(prefix)[0].lstrip()
        message = without_merged_todo_snapshot(message)
        if flatten_message_text(message.get("content")).lstrip().startswith(STEER_MARKER_OPEN):
            continue
        if not is_user_role_scaffolding(message) and (live_view := user_originated_turn_view(message)) is not None:
            ask = typed_ask_text(message)
            if ask is None:
                ask = _memory_query_text(live_view.get("content"))
            # A gateway renders the timestamp into the live text, so a carrier's ask or the stamp can carry one.
            return sanitize_context(strip_leading_message_timestamps(ask)[0]).strip()
    return ""


def _memory_turn_start(
    agent: Any, original_user_message: Any, turn_author: Optional[dict[str, Any]] = None,
    previous_message: str = "",
) -> tuple[str, dict[Any, Any]]:
    """Notify memory providers of the new turn; return the (card-masked) recall query and the
    turn handles the providers handed back. Called at the top of build_turn_context(), so a
    provider that starts its search here overlaps it with prompt assembly and compaction; with a
    pre_llm_call hook registered it is called once the hooks have let the prompt through. The caller keeps both in locals and passes them to _memory_prefetch()."""
    if not agent._memory_manager:
        return "", {}
    _query = _memory_query_text(original_user_message)
    # t_0171c33b: the turn-start recall query is masked for card numbers too; on a mask error send nothing.
    try:
        from agent.redact_cards import card_knob, mask_card_numbers
        if card_knob("mask_card_numbers_memory_capture"):
            _query = mask_card_numbers(_query) if _query else _query
            previous_message = mask_card_numbers(previous_message) if previous_message else previous_message
    except Exception:
        _query = previous_message = ""
    # The author rides along so a provider can attribute THIS turn, not whoever opened the session.
    _author = turn_author if isinstance(turn_author, dict) else {}
    _handles: dict[Any, Any] = {}
    with suppress(Exception):
        _handles = agent._memory_manager.on_turn_start(
            agent._user_turn_count, _query,
            model=getattr(agent, "model", "") or "",
            author_id=_author.get("id") or None, author_name=_author.get("name") or None,
            author_is_bot=bool(_author.get("is_bot")), session_id=agent.session_id or "",
            previous_message=previous_message,
            **{flag: True for flag, on in (("turn_shared", turn_is_shared(agent)),
                                           ("turn_uncounted", vars(agent).get("_turn_uncounted") is True)) if on},
        ) or {}
    return _query, _handles


def _memory_prefetch(agent: Any, _query: str, turn_handles: Optional[dict[Any, Any]] = None) -> str:
    """Prefetch external memory once before the tool loop (skipped on trivial prompts with no
    semantic signal). ``turn_handles`` are THIS turn's, from _memory_turn_start(): a provider that
    searched at turn start serves only the search its handle names. Returns the prefetch text
    (``""`` when nothing was injected)."""
    if not agent._memory_manager:
        return ""
    ext_prefetch_cache = ""
    with suppress(Exception):
        if not is_trivial_prompt(_query):
            ext_prefetch_cache = agent._memory_manager.prefetch_all(
                _query, session_id=agent.session_id, turn_handles=turn_handles) or ""
    # Deterministic recall indicator via _emit_status so the model can't silently
    # drop injected memory.
    if ext_prefetch_cache:
        with suppress(Exception):
            _recall_indicator = agent._memory_manager.describe_recall()
            if _recall_indicator:
                agent._emit_status(_recall_indicator)
    return ext_prefetch_cache


def _record_voice_transcript(agent: Any, msg: dict[str, Any]) -> None:
    """Record the spoken exchange this turn's voice note carries (set with the note by
    gateway/session_surface.py or tui_gateway/prompt_turn.py) on the user row, as structured data
    compaction reads instead of parsing ``api_content`` (#160155). One-shot, in every API mode: the
    flush writes it on a fresh row, and a row another writer materialized first is merged by id."""
    spoken = (getattr(agent, "_voice_live_transcript", "") or "").strip()
    agent._voice_live_transcript = ""
    if not spoken:
        return
    msg["display_metadata"] = {**(msg.get("display_metadata") or {}), VOICE_TRANSCRIPT_METADATA_KEY: spoken}
    from agent.agent_init_session import agent_interface
    from agent.session_persistence import _persist_lock
    with _persist_lock(agent):  # ``_row_id`` is written back under this lock (see _stamp_api_content_sidecar)
        row_id, store = msg.get("_row_id"), agent_interface(agent)
        if not isinstance(row_id, int) or store is None:
            return
        try:
            store.messages.merge_message_display_metadata(
                agent.session_id, row_id, display_kind=None, display_metadata={VOICE_TRANSCRIPT_METADATA_KEY: spoken})
        except Exception:
            logger.warning("voice transcript backfill failed for session=%s", agent.session_id or "none", exc_info=True)


def _stamp_turn_user_row(
    agent: Any, messages: list[Any], idx: int, ext_prefetch_cache: str, plugin_user_context: str,
    plugin_block_message: Any, original_user_message: Any, *, preflight_compressed: Any = None,
) -> None:
    """What the turn's user row records beside its content: the withheld prompt, the injected context
    (sidecar skipped for codex_app_server; list content carries it as a part in every mode) and, in
    every mode, the spoken transcript of a live-voice delegation."""
    if not (0 <= idx < len(messages) and messages[idx].get("role") == "user"):
        return
    if plugin_block_message:
        _withhold_blocked_prompt(agent, messages[idx], original_user_message)
        return
    if isinstance(messages[idx].get("content"), list):
        _append_multimodal_context(agent, messages[idx], ext_prefetch_cache, plugin_user_context)
    elif getattr(agent, "api_mode", None) != "codex_app_server":
        _stamp_api_content_sidecar(agent, messages, idx, ext_prefetch_cache, plugin_user_context)
    _record_voice_transcript(agent, messages[idx])


def _stamp_api_content_sidecar(
    agent: Any, messages: list[Any], current_turn_user_idx: int, ext_prefetch_cache: str,
    plugin_user_context: str, *, preflight_compressed: Any = None,
) -> None:
    """api_content sidecar — persist what you send: injected context lives only in the
    API copy, so stamp the exact sent bytes on the live dict for replay. ``preflight_compressed`` is
    upstream's argument, accepted and not read: ``_last_compaction_in_place`` decides (t_1bd794a7)."""
    _turn_user_msg = messages[current_turn_user_idx]
    live_content = _turn_user_msg.get("content")
    from agent.session_persistence import _persist_lock, durable_user_row_content, write_user_row_content
    # Match the row the flush wrote (persist override = clean transcript), not the live bytes.
    durable_content, _api_content = durable_user_row_content(
        agent, _turn_user_msg, live_content,
        compose_user_api_content(live_content or "", ext_prefetch_cache, plugin_user_context),
    )
    if _api_content is None or _api_content == durable_content:
        return
    _turn_user_msg["api_content"] = _api_content

    # When another writer materialized this turn's user row BEFORE the sidecar existed — in-place
    # preflight compaction, or a close/early flush that raced the prologue (#102194) — the crash
    # persist marker-skips the message and the stamp never reaches the DB, so the next turn replays
    # clean content and the request prefix diverges here. Both writers stamp ``_row_id`` on the live
    # dict, which is at once the proof a row exists and the address to update.
    #
    # Never widen this to an unconditional positional backfill — see set_latest_user_api_content.
    #
    # ``_row_id`` is read under ``_session_persist_lock``: a close flush holds it while it commits
    # the row and only then writes ``_row_id`` back (``sync_flushed_message_markers``). Read outside
    # it, the stamp can land in between, see no id, return — and the flush then marks the message
    # persisted with ``api_content = NULL``, leaving no writer to correct the row.
    with _persist_lock(agent):
        _row_id = _turn_user_msg.get("_row_id")
        # The flag is cleared at turn start and set only when a pass commits in place, so it names
        # the pass that wrote this row whether it was idle or preflight (t_1bd794a7: keyed on the
        # preflight-only ``compressed`` flag, an idle in-place commit matched 0 rows).
        _in_place_compacted = bool(getattr(agent, "_last_compaction_in_place", False))
        _db = getattr(agent, "_session_db", None)
        if _db is None or not (isinstance(_row_id, int) or _in_place_compacted):
            return
        # In-place compaction wrote the row from the LIVE dict, not through the persist override, so
        # the content guard must match the bytes it wrote (t_1bd794a7: guarding on the clean override
        # matched 0 rows and left the row with no sidecar).
        _row_content = live_content if _in_place_compacted else durable_content
        if _api_content == _row_content:
            return
        from agent.agent_init_session import agent_interface
        _store = agent_interface(agent)
        _db = _store.messages if _store is not None else _db
        try:
            if isinstance(_row_id, int):
                _written = write_user_row_content(agent, _turn_user_msg, agent.session_id, _row_id, _row_content,
                                                  api_content=_api_content)
            else:
                # Compacted copies carry no row id; positional is safe only because
                # archive_and_compact just made this message the newest active user row.
                _written = _db.set_latest_user_api_content(agent.session_id, _row_content, _api_content)
            if not _written:
                logger.warning("api_content backfill matched 0 rows for session=%s row=%s",
                               agent.session_id or "none",
                               _row_id if isinstance(_row_id, int) else "latest-active-user")
        except Exception:
            logger.warning("api_content backfill failed for session=%s", agent.session_id or "none", exc_info=True)


def carry_turn_sidecar_into_compacted(agent: Any, compressed: list[Any]) -> None:
    """A context engine may hand back a copy of this turn's user row taken before the sidecar was
    stamped (LCM's turn-start ingest, t_1bd794a7); give that copy the anchor's api_content so the
    compaction stores what was sent. Identity only: the one row carrying the anchor's uid, never a
    content match; a uid-less row equal to the anchor (a copy the uid never reached) is only logged."""
    anchor = getattr(agent, "_turn_user_row", None)
    uid = message_uid_or_none(anchor) if isinstance(anchor, dict) else None
    if not uid or not anchor.get("api_content") or any(m is anchor for m in compressed):
        return
    rows = [m for m in compressed if isinstance(m, dict) and m.get("role") == "user" and message_uid_or_none(m) == uid]
    stale = not rows and any(isinstance(m, dict) and m.get("role") == "user" and not message_uid_or_none(m)
                             and not m.get("api_content") and m.get("content") == anchor.get("content")
                             for m in compressed)
    if len(rows) > 1 or stale or (rows and rows[0].get("content") != anchor.get("content")):
        logger.warning("api_content not carried into the compacted copy of the current turn for session=%s "
                       "(%d rows carry its uid)", agent.session_id or "none", len(rows))
    elif rows and not rows[0].get("api_content"):
        rows[0]["api_content"] = anchor["api_content"]


def quarantine_oversized_user_prompt(
    agent: Any, row: dict[str, Any], typed: str, handoff: Optional[dict[str, Any]],
) -> bool:
    """Keep the original in display metadata and atomically replace both replay sources."""
    from agent.message_metadata import OVERSIZED_USER_PROMPT, WITHHELD_PROMPT
    from agent.agent_init_session import agent_interface
    from agent.session_persistence import _persist_lock, _turn_override, PENDING_USER_CONTENT_REWRITE
    from session_rules.turns import MERGED_TURN_SPANS

    placeholder, spans = OVERSIZED_USER_PROMPT, None
    if handoff is not None:
        handoff_text = flatten_message_text(handoff.get("content")).strip()
        if handoff_text:
            placeholder = f"{handoff_text}\n\n{placeholder}"
    else:
        placeholder, spans = _turn_override(row, row.get("content"), placeholder,
                                            getattr(agent, "_current_turn_message_uid", None))
    # As for a vetoed prompt: a typed-ask stamp holds the oversized text and must leave the row with it.
    metadata = {WITHHELD_PROMPT: typed, TYPED_ASK: None}
    with _persist_lock(agent):
        db, store = getattr(agent, "_session_db", None), agent_interface(agent)
        db = store.messages if store is not None else db
        row_id = row.get("_row_id") or row.get("_db_persisted_row_id")
        if db is not None and isinstance(row_id, int):
            try:
                # ``display_metadata`` merge-patches the row's metadata and clears its ``api_content``.
                if not db.set_user_message_content(agent.session_id, row_id, placeholder, metadata):
                    return False
            except Exception:
                logger.warning("Oversized user prompt rewrite failed for session=%s row=%s",
                               agent.session_id, row_id, exc_info=True)
                return False
        row.pop(PENDING_USER_CONTENT_REWRITE, None)
        row.pop("api_content", None)
        row["content"] = placeholder
        if spans is None:
            row.pop(MERGED_TURN_SPANS, None)
        else:
            row[MERGED_TURN_SPANS] = spans
        row["display_metadata"] = {k: v for k, v in {**(row.get("display_metadata") or {}), **metadata}.items()
                                   if v is not None}
        agent._persist_user_message_override = OVERSIZED_USER_PROMPT
    return True


def _append_multimodal_context(
    agent: Any, turn_user_msg: dict[str, Any], ext_prefetch_cache: str, plugin_user_context: str,
    *, preflight_compressed: Any = None,
) -> None:
    """Multimodal (list) content takes no string sidecar: the turn's context becomes a durable
    text part on the current turn's live list (the gateway must-deliver-note channel, #71998),
    so wire, persisted row, compaction and replay all carry the same parts. Runs once per turn,
    before the first request; historical rows are never touched.

    A user row another writer materialized BEFORE the prologue (in-place preflight compaction,
    a close/early flush that raced it) is updated in place: the crash persist marker-skips that
    message, so without this a resumed session replays a view the model never saw. Same
    ``_row_id``-under-lock protocol as the string sidecar backfill; the row keeps its writer's
    shape (compaction inserted the raw parts, a flush the text projection). ``preflight_compressed``:
    as in ``_stamp_api_content_sidecar``."""
    _mm_ctx = compose_multimodal_context_part(ext_prefetch_cache, plugin_user_context)
    if _mm_ctx:
        _stamp_typed_ask_once(agent, turn_user_msg)
    # A stamp means injected context landed on the parts (here or as gateway notes): backfill either way.
    appended = append_notes_to_multimodal_content(turn_user_msg.get("content"), _mm_ctx)
    if not appended and typed_ask_text(turn_user_msg) is None:
        return
    from agent.session_persistence import _persist_lock, write_user_row_content
    from session_rules.turns import _durable_content

    with _persist_lock(agent):
        _row_id = turn_user_msg.get("_row_id")
        _db = getattr(agent, "_session_db", None)
        if _db is None or not isinstance(_row_id, int):
            return
        # Same predicate as the string stamp: an idle or preflight in-place commit (t_1bd794a7).
        _in_place_compacted = bool(getattr(agent, "_last_compaction_in_place", False))
        content = turn_user_msg["content"] if _in_place_compacted else _durable_content(turn_user_msg["content"])
        try:
            write_user_row_content(agent, turn_user_msg, agent.session_id, _row_id, content,
                                   display_metadata_patch=typed_ask_fields(turn_user_msg))
        except Exception:
            logger.warning("multimodal context backfill failed for session=%s", agent.session_id or "none", exc_info=True)


def _persist_turn_start(
    agent: Any, messages: list[Any], conversation_history: Optional[list[Any]],
    pending_cli_message: Any,
) -> None:
    """Crash-resilience: persist the inbound user turn once, with final api_content,
    before the first LLM call. Same critical section as CLI close persistence; retries
    the row create if the pre-compression attempt failed transiently."""
    def _ensure_and_persist() -> None:
        agent._ensure_db_session()
        agent._persist_session(messages, conversation_history)

    _persist_under_lock(
        agent, _ensure_and_persist,
        "Early turn-start session persistence failed for session=%s", pending_cli_message,
    )


def build_turn_context(
    agent, user_message: Any, system_message: Optional[str],
    conversation_history: Optional[list[dict[str, Any]]], task_id: Optional[str], stream_callback,
    persist_user_message: Optional[Any], persist_user_timestamp: Optional[float]=None,
    persist_user_platform_id: Optional[str]=None, *, persist_user_display_kind: Optional[str]=None,
    persist_user_display_metadata: Optional[dict[str, Any]]=None, turn_author: Optional[dict[str, Any]]=None,
    restore_or_build_system_prompt,
    install_safe_stdio, sanitize_surrogates, summarize_user_message_for_log, set_session_context,
    set_current_write_origin, ra,
    title_user_message: Optional[str]=None,
) -> TurnContext:
    """Run the once-per-turn setup and return the loop's input context.

    Helpers are passed in to avoid an import cycle with ``agent.conversation_loop``.
    Order matters: the DB session row is created only AFTER the system prompt is built
    (else it persists system_prompt=NULL and costs a cache miss) and BEFORE preflight
    compression."""
    # The updater imports transcript helpers here without the full prompt builder.
    from agent.surface_switch import stage_turn_reply_surface
    from agent.turn_context_compaction import CompactionOutcome, run_turn_start_compaction

    turn_trace_mark("prompt_start")
    # Guard stdio against OSError from broken pipes (systemd/headless/daemon).
    install_safe_stdio()

    # Reset first: a cached gateway agent must never carry the previous turn's bot author into a human turn.
    turn_author = parse_turn_author(turn_author)
    agent._turn_author, agent._turn_words = turn_author, None

    # Recover a rotated session before binding log/turn ids or copying client history so
    # everything in this turn belongs to the canonical child.
    recovered_history = recover_rotated_compression_session(agent)
    if recovered_history is not None:
        conversation_history = recovered_history
        record_data_use(data_use_requirement(recovered_history))  # the turn's floor was seeded from the stale history
    # After recovery, so the bot-to-bot chain is keyed by the session id this turn's sends use.
    from agent.bot_chain import on_turn_start as _bot_chain_turn_start
    _bot_chain_turn_start(agent, turn_author, persist_user_display_kind, persist_user_message or user_message)
    # Set every turn so a cached agent never carries a wake turn's kind into the human turn after it.
    agent._turn_display_kind = persist_user_display_kind

    # Tag log records on this thread with the session ID for ``hermes logs``; bind the
    # skill write-origin ContextVar; restore the primary runtime after a fallback turn.
    # NOTE: the DB session row is created later, AFTER the system prompt is restored/built (see
    # _ensure_db_session() below the system-prompt block). Creating it here — before _cached_system_prompt
    # is populated — inserts a row with system_prompt=NULL on a fresh API/gateway agent that carries
    # client-managed history, which then trips the "stored system prompt is null; rebuilding from scratch"
    # warning and a needless first-turn prefix cache miss. (Issue #45499.)
    set_session_context(agent.session_id)
    set_current_write_origin(getattr(agent, "_memory_write_origin", "assistant_tool"))
    from tools.skill_provenance import set_review_attended
    set_review_attended(getattr(agent, "_review_attended", False))

    if isinstance(user_message, str):
        user_message = sanitize_surrogates(user_message)
    if isinstance(persist_user_message, str):
        persist_user_message = sanitize_surrogates(persist_user_message)
    # E11: received text never carries the harness's route-note marker. Unconditional: the
    # harness's own note never enters here (route_identity._persist_note appends it per call),
    # so no declared display kind may opt received text out of the relabel.
    raw_persist_content = persist_user_message if persist_user_message is not None else user_message
    user_message = relabel_route_note_content(user_message)
    persist_user_message = relabel_route_note_content(persist_user_message)
    # t_90c8b36c: card numbers in inbound user text, only when security.mask_card_numbers_user_messages
    # is on (default off: it changes what the owner typed). After the raw capture, like the relabel.
    from agent.redact_cards import mask_user_message_content
    user_message = mask_user_message_content(user_message)
    persist_user_message = mask_user_message_content(persist_user_message)
    if isinstance(title_user_message, str):
        title_user_message = mask_user_message_content(title_user_message)

    # Turn identity is bound BEFORE the primary restore: its recovery /
    # restore_refused ledger rows belong to THIS turn (C7 k73).
    effective_task_id, turn_id = _bind_turn_identity(
        agent, task_id, stream_callback, persist_user_message,
        persist_user_timestamp, persist_user_platform_id,
    )
    agent._restore_primary_runtime()
    from agent.fallback_notice import fallback_notice_hidden, surface_hidden_fallback
    surface_hidden_fallback(agent)
    if getattr(agent, "_pending_fallback_notice", None) and not fallback_notice_hidden(agent):
        # A switch decided before this turn (primary credentials failed at build) is announced before the
        # turn starts, like an in-turn switch is announced when it happens: never after the answer. A
        # background wake turn leaves it pending for the next turn the user is watching.
        agent._emit_pending_fallback_notice()
    # A slot-configured seat follows a re-rendered model-slots.json from this turn on.
    from agent.model_slots import refresh_slot_for_turn
    refresh_slot_for_turn(agent)
    _publish_runtime_main(agent)
    _publish_cron_auto_model(agent)
    _refresh_mcp_tools_between_turns(agent)
    _reset_per_turn_agent_state(agent)

    _preview_text = summarize_user_message_for_log(user_message)
    _msg_preview = _preview_text[:80] + ("..." if len(_preview_text) > 80 else "")
    _turn_fmt = (
        "conversation turn: session=%s model=%s provider=%s platform=%s history=%d msg=%r"
    )
    _turn_args = [
        agent.session_id or "none", agent.model, agent.provider or "unknown",
        agent.platform or "unknown", len(conversation_history or []),
        _msg_preview.replace("\n", " "),
    ]
    # Fork turns (background review, side questions) reuse the parent's session_id and
    # model; tag their turn-start line so logs can tell them apart (#118693).
    if (_turn_origin := getattr(agent, "_turn_origin", None)):
        _turn_fmt += " origin=%s"
        _turn_args.append(_turn_origin)
    logger.info(_turn_fmt, *_turn_args)

    # Before this turn's message is appended and compaction rebinds the history.
    previous_user_message = _previous_user_message_text(conversation_history) if agent._memory_manager else ""

    # Initialize conversation without mutating caller-owned history. Native
    # image bytes live for exactly the turn that loaded them; at the next user
    # boundary they become the same text projection written to SessionDB.
    messages, degraded_prior_images = _degrade_prior_turn_multimodal_messages(
        list(conversation_history) if conversation_history else []
    )
    if degraded_prior_images:
        logger.info(
            "expired %d prior-turn image payload(s) to text summaries (session=%s)",
            degraded_prior_images,
            agent.session_id or "none",
        )
    # Repair merges adjacent user rows by rewriting the survivor's fields in place.
    agent._pre_turn_history = [dict(m) if isinstance(m, dict) and m.get("role") == "user" else m for m in messages]
    user_msg, pending_cli_message = _stage_turn_user_message(
        agent, user_message, persist_user_message, persist_user_timestamp,
        persist_user_platform_id, persist_user_display_kind, persist_user_display_metadata,
        raw_persist_content=raw_persist_content,
    )
    _hydrate_from_history(agent, conversation_history)
    # Every estimator this turn prices images at the cost learned from this model's real usage.
    bind_image_token_cost(agent)
    agent._marks_shared_turns = group_capture_off(vars(agent).get("_memory_manager"))
    if agent._marks_shared_turns:
        open_turn(messages, user_msg, turn_is_shared(agent))   # before the flush that stores its row
    agent._opener_mark = shared_mark(user_msg)
    # Append the user message now that close persistence is safe.
    append_message(messages, user_msg)
    current_turn_user_idx = len(messages) - 1
    agent._persist_user_message_idx = current_turn_user_idx
    agent._turn_user_row = user_msg   # t_b83a6cf7: the anchor every re-anchor finds by identity
    # A value, not an index: compaction may move or merge rows before the end-of-turn memory sync reads it.
    agent._turn_user_at = user_msg.get("timestamp")

    agent._user_turn_count += 1
    # cache_ttl auto: a person's chat moves from 5m to 1h once this message finds its 5m entry expired.
    maybe_upgrade_cache_tier(agent)
    # Turn-initiator state for per-request provider headers: the first API call of this
    # user turn is user-initiated; tool-loop follow-ups are agent-initiated.
    agent._is_user_initiated_turn = True

    # Preserve the original user message (no nudge injection).
    original_user_message = persist_user_message if persist_user_message is not None else user_message
    should_review_memory = tick_memory_nudge(agent, persist_user_display_kind)
    _emit_reaction(agent, original_user_message, persist_user_display_kind)
    # Memory providers hear about the turn as soon as its message is known: a provider that
    # searches here (mem0) overlaps that search with everything below up to _memory_prefetch().
    # A vetoed prompt never leaves the host, so while a pre_llm_call hook can still veto it the
    # start waits for that verdict (below, before compaction).
    _memory_waits_for_veto = _prompt_may_be_vetoed(agent)
    _memory_query, _memory_turn_handles = ("", {}) if _memory_waits_for_veto else _memory_turn_start(
        agent, original_user_message, turn_author, previous_user_message)

    if not agent.quiet_mode:
        agent._safe_print(
            f"💬 Starting conversation: '{_preview_text[:60]}"
            f"{'...' if len(_preview_text) > 60 else ''}'"
        )

    # System prompt is cached per session for prefix caching. A warm agent (kept across turns)
    # first adopts any `hermes sessions refresh-prompts` request recorded since it set its prompt.
    refresh_warm_prompt(agent, system_message, conversation_history)
    if agent._cached_system_prompt is None:
        restore_or_build_system_prompt(agent, system_message, conversation_history)
    active_system_prompt = agent._cached_system_prompt
    # `/delegation <backend> --now`: after the pin restore, so a fresh agent rebuilds too.
    from agent.delegation_backends import apply_requested_tool_rebuild
    apply_requested_tool_rebuild(agent)

    # Bot Mode DM tool — injected ONLY into a bot's canonical "Bot Chat" session (same
    # gate as the protocol section); gate is session-stable, so cache-safe.
    try:
        from tools.message_agent_tool import ensure_message_agent_tool

        ensure_message_agent_tool(agent)
    except Exception:
        logger.debug("message_agent injection skipped", exc_info=True)

    _ensure_session_row(agent, pending_cli_message)

    # A turn interrupted before admission could not write its accepted input because
    # it did not own the session lease. Persist that carried-forward row now, before
    # compaction can rewrite or drop it.
    from agent.session_persistence import _PERSIST_AFTER_ADMISSION_INTERRUPT

    if conversation_history and any(
        isinstance(msg, dict) and msg.get(_PERSIST_AFTER_ADMISSION_INTERRUPT)
        for msg in conversation_history
    ):
        agent._flush_messages_to_session_db(conversation_history, conversation_history)

    # Before turn-start compaction: its summary request quotes recent user turns, this one included,
    # so a vetoed prompt skips it (the turn makes no model call at all).
    _blocks: list[str] = []
    plugin_user_context = _collect_pre_llm_call_context(
        agent, effective_task_id=effective_task_id, turn_id=turn_id,
        original_user_message=original_user_message, messages=messages,
        conversation_history=conversation_history, blocks=_blocks,
    )
    plugin_block_message = _blocks[0] if _blocks else ""  # first veto wins
    if _memory_waits_for_veto and not plugin_block_message:
        _memory_query, _memory_turn_handles = _memory_turn_start(
            agent, original_user_message, turn_author, previous_user_message)
    compaction = CompactionOutcome(
        messages=messages, active_system_prompt=active_system_prompt,
        conversation_history=conversation_history, current_turn_user_idx=current_turn_user_idx,
    ) if plugin_block_message else run_turn_start_compaction(
        agent, messages=messages, system_message=system_message,
        active_system_prompt=active_system_prompt, conversation_history=conversation_history,
        current_turn_user_idx=current_turn_user_idx, user_message=user_message,
        effective_task_id=effective_task_id,
    )
    messages = compaction.messages
    active_system_prompt = compaction.active_system_prompt
    conversation_history = compaction.conversation_history
    current_turn_user_idx = compaction.current_turn_user_idx
    # Check what will actually reach the model: compaction may have dropped a notice
    # seen during restore, or retained it across a rotation that reset the flush history.
    stage_turn_reply_surface(agent, active_system_prompt, messages)
    stage_skills_index_note(agent, active_system_prompt, messages)
    from agent.voice_turn_route import voice_turn_note
    spoken_reply_note = voice_turn_note(agent)
    plugin_user_context = _merge_gateway_notes(
        agent, messages, current_turn_user_idx, plugin_user_context, spoken_reply_note
    )
    plugin_user_context = _merge_turn_handoff_context(
        agent, messages, current_turn_user_idx, plugin_user_context
    )
    plugin_user_context = _merge_skill_hints(
        agent, messages, current_turn_user_idx, original_user_message, plugin_user_context
    )

    _bind_interrupt_scope(agent, ra)
    # A vetoed prompt never leaves the host: no external-memory prefetch, no titling call.
    ext_prefetch_cache = "" if plugin_block_message else _memory_prefetch(
        agent, _memory_query, _memory_turn_handles)

    # Title the session now: titling depends only on the user's ask (before any injected
    # context lands on list content), so it runs concurrently with the turn. Daemon thread,
    # no-op once titled; it ensures the session row itself.
    if not plugin_block_message:
        _maybe_title_session_at_turn_start(agent, messages, title_user_message)

    _stamp_turn_user_row(agent, messages, current_turn_user_idx, ext_prefetch_cache, plugin_user_context,
                         plugin_block_message, original_user_message)

    _persist_turn_start(agent, messages, conversation_history, pending_cli_message)

    turn_trace_mark("prompt_built")
    return TurnContext(
        user_message=user_message, original_user_message=original_user_message, messages=messages,
        conversation_history=conversation_history, active_system_prompt=active_system_prompt,
        effective_task_id=effective_task_id, turn_id=turn_id,
        current_turn_user_idx=current_turn_user_idx, should_review_memory=should_review_memory,
        plugin_user_context=plugin_user_context, plugin_block_message=plugin_block_message,
        ext_prefetch_cache=ext_prefetch_cache, preflight_compression_blocked=compaction.blocked,
        spoken_reply_note=spoken_reply_note,
    )


def _backfill_committed_api_content(agent: Any, msg: dict[str, Any], composed: str) -> bool:
    """Persist ``composed`` onto an already-committed user row before sending it.

    Mid-turn compaction commits its summary / restatement row to ``state.db`` with
    ``api_content = NULL`` and ``_db_persisted = True``, so later flushes skip it.
    Mirroring ``_stamp_api_content_sidecar``, write the exact bytes via the row-addressed
    CAS before sending; return ``False`` (caller sends the committed bare content that
    the next turn will replay) if the store refuses or cannot address the row.
    """
    from agent.context_compressor import _DB_PERSISTED_MARKER

    if not msg.get(_DB_PERSISTED_MARKER) or getattr(agent, "api_mode", None) == "codex_app_server":
        return True
    from agent.session_persistence import _persist_lock

    with _persist_lock(agent):
        _db = getattr(agent, "_session_db", None)
        if _db is None:
            msg["api_content"] = composed
            return True
        if getattr(agent, "_persist_disabled", False):
            return False
        row_id = msg.get("_row_id")
        if isinstance(row_id, bool) or not isinstance(row_id, int) or row_id <= 0:
            return False
        from agent.agent_init_session import agent_interface

        store = agent_interface(agent)
        target = store.messages if store is not None else _db
        setter = getattr(target, "set_message_api_content", None)
        if not callable(setter):
            return False
        try:
            updated = bool(setter(agent.session_id, row_id, msg.get("content"), composed))
        except Exception:
            logger.warning(
                "mid-turn api_content backfill failed for session=%s row_id=%s",
                getattr(agent, "session_id", None) or "none", row_id, exc_info=True,
            )
            return False
        if updated:
            msg["api_content"] = composed
        return updated


def _request_context_row(agent: Any, messages: list, has_context: Any) -> Any:
    """The row that carries this turn's ephemeral context on the wire when no row proves the turn: the request's
    final user message when first chosen, kept for every later iteration while that row is still in the
    projection (a replaced projection chooses again). Request-only: it is never bound, stamped or persisted."""
    row = agent._request_context_row
    if not (has_context and agent._current_turn_message_uid):
        return None
    if not any(m is row for m in messages):
        last = messages[-1] if messages else None
        row = last if isinstance(last, dict) and last.get("role") == "user" else None
    agent._request_context_row = row
    return row


def _relabel_replay_row(msg: dict[str, Any], api_msg: dict[str, Any], call_names: dict[Any, Any]) -> None:
    """E11 at replay: a remote tool row persisted raw (a Codex-native / foreign-MCP result, named
    ``mcp.<server>.<tool>`` and mirrored as Codex received it) is relabelled on the wire copy for every
    provider this builder serves. The Codex runtime never replays through here (its history seed is
    separate), so Codex stays byte-identical. Rows already relabelled at creation are unchanged.

    User rows: every one is relabelled except a harness note (``display_kind="route_note"``, E11(b)).
    A raw user row can survive in the store (the pending-rewrite flush bound appends the relabelled
    copy and leaves the raw row active); ingest already sent the relabelled bytes, so the relabel is
    idempotent and the cache prefix is unchanged."""
    from agent.tool_dispatch_helpers import tool_output_relabels_route_notes

    if msg.get("role") == "assistant":
        for call in msg.get("tool_calls") or ():
            if isinstance(call, dict) and isinstance(call.get("function"), dict):
                call_names[call.get("id")] = call["function"].get("name")
        return
    if msg.get("role") == "user":
        if msg.get("display_kind") != ROUTE_NOTE_DISPLAY_KIND:
            # Only the note prefix the harness RECORDED on the row (route_identity._persist_note) stays raw.
            api_msg["content"] = relabel_replayed_user_content(api_msg.get("content"),
                                                               recorded_route_note_prefix(msg))
        return
    if msg.get("role") != "tool":
        return
    name = msg.get("tool_name") or msg.get("name") or call_names.get(msg.get("tool_call_id"))
    if tool_output_relabels_route_notes(name):
        api_msg["content"] = relabel_route_note_content(api_msg.get("content"))  # sidecar-exempt: wire copy, the sidecar was substituted before


def age_resumed_confirmations(agent: Any, messages: list[dict[str, Any]], *, now: float) -> list[dict[str, Any]]:
    """Request copy of ``messages`` (same length) with each resumed high-risk confirmation aged.

    Resume loaders build rows without their arrival time; the TUI hands the stored time of each
    resumed confirmation row as ``agent._replay_row_timestamps`` ({row id: epoch}). A plain row gets
    that ``timestamp`` so replay expiry can age it. A row whose confirmation was merged IN FRONT of
    newer text (``MERGED_TURN_PREFIX``: an unanswered confirmation absorbing the next prompt) has
    only that prefix replaced by the expiry sentinel when stale, ALWAYS, so the newer text survives
    as typed (even when it is itself, or quotes, a confirmation). Rows
    are copied, never mutated."""
    from agent.replay_cleanup import (
        _DANGEROUS_CONFIRMATION_EXPIRY_SECONDS, _EXPIRED_CONFIRMATION_SENTINEL, is_dangerous_confirmation,
    )

    stamps = getattr(agent, "_replay_row_timestamps", None)
    if not isinstance(stamps, dict) or not stamps:
        return messages
    out = []
    for msg in messages:
        # A row the agent merged keeps the first part's id; the absorbed parts' stamps count too, oldest winning.
        found = [stamps[i] for i in (msg.get("_row_id"), *(msg.get("_absorbed_row_ids") or ()))
                 if isinstance(i, int) and i in stamps] if isinstance(msg, dict) else []
        stamp = min(found) if found else None
        own = msg.get("timestamp") if isinstance(msg, dict) else None
        # A row that has a time keeps it unless the map's is OLDER (a branch copy: never fresh on the branch).
        if stamp is None or (own is not None and not (isinstance(own, (int, float)) and stamp < own)):
            out.append(msg)
            continue
        head, content = msg.get(MERGED_TURN_PREFIX), msg.get("content")
        rest = content[len(head) + 2:] if (isinstance(head, str) and head and isinstance(content, str)
                                            and content.startswith(head + "\n\n")) else None
        if rest is None or not is_dangerous_confirmation(head):
            out.append({**msg, "timestamp": stamp})
            continue
        if 0 <= now - stamp <= _DANGEROUS_CONFIRMATION_EXPIRY_SECONDS:
            out.append(msg)
            continue
        aged = {**msg, "content": _EXPIRED_CONFIRMATION_SENTINEL + "\n\n" + rest}
        if is_dangerous_confirmation(rest):
            # Two stored confirmations merged by the loader still collapse on replay (the rest of a
            # prefix row is aged too); on this turn's own row the stamp is inert (never canonicalized).
            aged["timestamp"] = stamp
        drop_stale_api_content(aged)
        out.append(aged)
    return out


def build_api_messages(
    agent: Any, messages: list[dict[str, Any]], *, current_turn_user_idx: Any,
    ext_prefetch_cache: Any, plugin_user_context: Any, active_system_prompt: Any,
) -> tuple[list[dict[str, Any]], str]:
    """Build the wire copy of ``messages`` for one API call plus the effective system
    message. Returns ``(api_messages, effective_system)``.

    Prompt-cache invariant: historical rows replay their ``api_content``
    sidecar (the exact bytes sent live) so the prefix stays byte-stable; the current
    user turn reuses the prologue's stamp (or composes live when a caller bypassed the
    prologue). Ephemeral context (prefetch, ``pre_llm_call`` hooks,
    ``ephemeral_system_prompt``) is added at API time only — ``messages`` stays untouched
    beyond the sidecar stamp, and the system prompt is built ONCE per session and
    replayed verbatim."""
    from agent.agent_runtime_helpers import fill_empty_non_final_wire_payload
    from agent.conversation_loop import _clone_message_for_send
    from agent.message_sanitization import neutralize_failed_turn_notice_rows
    from agent.replay_cleanup import canonicalize_replay_history
    from tools.delegate_tool_fork import mark_fork_cut

    has_current = isinstance(current_turn_user_idx, int) and 0 <= current_turn_user_idx < len(messages)
    current_turn_message = messages[current_turn_user_idx] if has_current else None
    overlay = None if has_current else _request_context_row(agent, messages, plugin_user_context or ext_prefetch_cache)

    # Replay consumers canonicalize the persisted prefix on read; the request copy must
    # carry the same bytes or a resume diverges mid-prefix. Only the rows BEFORE this
    # turn's user message are the replayed prefix — rows this turn appended (its tool
    # calls/results) are live and must never be rewritten between iterations. The
    # expiry clock is the turn's admission time, frozen in _reset_per_turn_agent_state.
    # Without an anchor (compaction found no surviving user row) there is no provable
    # persisted prefix, so nothing is canonicalized. The clock is stamped once per turn in
    # _reset_per_turn_agent_state; a caller that skipped the prologue fails loudly here
    # rather than silently un-freezing it.
    turn_now = agent._current_turn_timestamp
    split = current_turn_user_idx if has_current else 0
    # Resumed high-risk confirmations are aged on this request copy only (the history stays as
    # loaded); a resumed confirmation that repair merged into this turn's row is covered too.
    overlay_idx = next((i for i, m in enumerate(messages) if m is overlay), -1) if overlay is not None else -1
    messages = age_resumed_confirmations(agent, messages, now=turn_now)
    if has_current:
        current_turn_message = messages[current_turn_user_idx]
    if overlay_idx >= 0:
        overlay = messages[overlay_idx]
    canonical_messages = canonicalize_replay_history(messages[:split], now=turn_now) + messages[split:]
    # Failed-turn notice rows go out as their wire marker (t_f9acc071), on this request copy only:
    # the history (and anything that persists it, e.g. compaction) keeps the stored notice.
    canonical_messages = neutralize_failed_turn_notice_rows(canonical_messages)
    # Disambiguate folded calls sharing a provider ID via distinct durable occurrence UIDs
    # BEFORE PERSISTENCE_ONLY_MESSAGE_FIELDS strips TOOL_CALL_UIDS / TOOL_CALL_UID below.
    from session_rules.recovery import alias_duplicate_occurrence_wire_ids
    canonical_messages = alias_duplicate_occurrence_wire_ids(canonical_messages)
    api_messages = []
    # A provider that keeps its own transcript (a bridge over a resident CLI session) is told each row's ids and
    # not sent the harness-authored interrupt-close row (t_f40dc54a): it never produced that reply, and answers it
    # with a full-history re-mint. Looked up once per request; an error reads as no (row sent, no ids).
    _owns_transcript = provider_owns_transcript(getattr(agent, "provider", None))
    _tool_call_names: dict[Any, Any] = {}  # call id -> tool name, for result rows that carry no name
    # Only the Responses converter needs the root boundary. Mark its wire copy, not durable
    # history or unrelated transports: later user-role nudges must not renew a task deadline.
    root = len(canonical_messages) - (len(messages) - split) if has_current else len(canonical_messages)
    for idx, msg in enumerate(mark_fork_cut(agent, canonical_messages, root if has_current else 0)):
        if _owns_transcript and is_interrupt_close_row(msg):
            continue
        # Metadata-only provider events (fork, agent/confab_notice.py) are durable UI
        # rows, never system instructions in the provider request.
        if is_metadata_only_tool_notice(msg):
            continue
        # Structural clone, NOT msg.copy(): in-place transforms below must not reach
        # persisted history via nested containers; see _clone_message_for_send.
        api_msg = _clone_message_for_send(msg)
        # api_content is bookkeeping (exact bytes sent), never a provider field — pop
        # it from EVERY outgoing copy. Persistence/display fields (display_*, _row_id,
        # timestamp) are local bookkeeping: strict OpenAI backends reject unknown keys
        # and only chat-completions strips underscore keys. The token estimator drops
        # the same set, so it never prices bytes the provider never receives.
        _api_content = api_msg.pop("api_content", None)
        for key in PERSISTENCE_ONLY_MESSAGE_FIELDS:
            api_msg.pop(key, None)
        # display_metadata just went; keep its replay price for the request estimate (popped after it).
        if isinstance(api_msg, dict) and (_replay_tokens := stamped_reasoning_tokens(msg)):
            api_msg[REQUEST_REASONING_TOKENS] = _replay_tokens
        if _owns_transcript:
            attach_identity(agent, api_msg, msg)

        # Inject ephemeral context (memory prefetch + pre_llm_call user hooks)
        # at API time only; `messages` is untouched beyond the api_content stamp.
        if msg is current_turn_message and msg.get("role") == "user":
            if isinstance(_api_content, str) and _api_content:
                # Reuse the prologue's stamp so sidecar and wire cannot drift
                # and every pass this turn sends identical bytes.
                api_msg["content"] = _api_content
            else:
                # Callers that bypass the prologue stamping: compose live.
                _composed = compose_user_api_content(
                    api_msg.get("content", ""), ext_prefetch_cache, plugin_user_context
                )
                if _composed is not None and _backfill_committed_api_content(agent, msg, _composed):
                    api_msg["content"] = _composed
        elif msg is overlay:
            # No row proves this turn (a context engine rebuilt the rows): nothing durable is overridden, but the
            # turn's ephemeral context still reaches the request (wire copy only), on every iteration.
            api_msg["content"] = _with_ephemeral_context(api_msg.get("content"), ext_prefetch_cache, plugin_user_context)  # sidecar-exempt: wire copy, no row proves this turn
        elif (
            isinstance(_api_content, str) and _api_content
            and msg.get("role") in _API_CONTENT_SIDECAR_ROLES
        ):
            # Historical row: replay the exact bytes sent live so the prompt-cache
            # prefix stays byte-stable. User rows carry the injection sidecar; user
            # and assistant rows may carry a sanitize-divergence sidecar; a tool row
            # carries the spill reference that replaced its flushed output.
            api_msg["content"] = _api_content  # sidecar-exempt: this IS the substitution
        _relabel_replay_row(msg, api_msg, _tool_call_names)

        # Replay stored reasoning on every carrier the active route reads (and strip the
        # rest): message_sanitization.reasoning_replay_route owns the decision.
        agent._copy_reasoning_content_for_api(msg, api_msg)
        api_msg.pop("finish_reason", None)  # rejected by strict APIs (e.g. Mistral)
        # Fill empty non-final user/assistant wire copies so the pre-call sanitizer
        # stops re-healing and flooding errors.log; durable history is untouched.
        # After the reasoning copy so thinking-only turns keep payload.
        fill_empty_non_final_wire_payload(api_msg, is_final=(idx == len(canonical_messages) - 1))
        # _thinking_prefill survives intentionally: the drop pass below needs it.
        # Strip length-continuation marks; some transports keep underscore keys.
        api_msg.pop("_length_continuation_fragment", None)
        api_msg.pop("_length_continuation_nudge", None)
        if msg.get("role") == "user" and _str_attr(agent, "api_mode") == "codex_responses":
            attach_author(api_msg, msg)
            if idx > root:
                api_msg["_turn_continuation"] = True
        # Strict providers reject the Codex Responses fields; new dicts keep the internal list for Codex.
        project_tool_calls(agent, api_msg)
        api_messages.append(api_msg)

    # Rows rebuilt from the session DB carry ``[screenshot]`` lines: re-attach the newest retained
    # images on this wire copy (vision.replay_recent_images; native image input only).
    from agent.image_replay import replay_for_agent
    replay_for_agent(agent, api_messages)

    # Reuse route-scoped image shrinks from an earlier 413/400 recovery on this agent so later
    # tool iterations and replayed turns keep a stable prompt-cache prefix without re-rejecting.
    from agent.conversation_compression_image_shrink import apply_cached_image_shrinks
    apply_cached_image_shrinks(agent, api_messages)

    # A provider-rejected Anthropic signature is suppressed outside canonical history and
    # survives fresh request construction / process resume via session model_config.
    from agent.anthropic_thinking_replay import apply_rejected_thinking_suppression
    apply_rejected_thinking_suppression(agent, api_messages)

    # Final system message = cached prompt + ephemeral additions (API-time only).
    # Plugin/recall context goes into the user message, never the system prompt: the
    # prompt is built ONCE per session and replayed verbatim (stable cache prefix).
    effective_system = active_system_prompt or ""
    if agent.ephemeral_system_prompt:
        effective_system = (effective_system + "\n\n" + agent.ephemeral_system_prompt).strip()
    if effective_system:
        api_messages = [{"role": "system", "content": effective_system}] + api_messages
    return api_messages, effective_system
