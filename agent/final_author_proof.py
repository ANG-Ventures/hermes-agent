"""final_author: a positive proof that the delivered final text is the model's own reply.

Design: card t_b6c1adf0, DESIGN-final-author-narrow-r3.md (built by t_e0499ad8). The label is
``model`` only when every link below holds; anything else is ``runtime``. Nothing clears a flag.

- ``WireSeal``: written only by ``run_codex_stream`` on the one verified route, for one physical
  attempt that ended on an acknowledged ``response.completed`` with one clean final message.
- ``FinalProof``: minted only at the end of the normal accepted-final branch of
  ``finish_text_response`` into the ``AuthorshipHolder`` the gateway bound for this turn.
- ``MUTATOR_LATCH``: one-way, process-lifetime. Set the first time an answer-reaching hook or
  middleware is registered or about to be dispatched. Once set, nothing mints and nothing already
  minted is delivered or looked up as ``model``. Only a process restart clears it.

Limit (owner ruling 2026-12-16): with a NeMo Relay managed-execution consumer active (for example
the shared-metrics subscriber), no seal is written, so every reply is ``runtime``.
"""

from __future__ import annotations

import contextvars
import logging
import threading
import uuid
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

MODEL = "model"
RUNTIME = "runtime"

# (provider, api_mode, https host+path, model sent). Adding a route is a reviewed code change.
VERIFIED_ROUTES = frozenset({
    ("openai-codex", "codex_responses", "chatgpt.com/backend-api/codex", "gpt-6.2-sol"),
})

# Hook names that cannot reach the answer object or the answer text. Every VALID_HOOKS name is
# in exactly one of ANSWER_SAFE_HOOKS / ANSWER_REACHING_HOOKS (tests enforce it); an unknown name
# counts as answer-reaching.
ANSWER_REACHING_HOOKS = frozenset({"post_api_request", "transform_llm_output"})
ANSWER_SAFE_HOOKS = frozenset({
    "agent_loop_stopped", "api_request_error", "gateway_platform_event", "kanban_task_blocked",
    "kanban_task_claimed", "kanban_task_completed", "on_interim_message", "on_kanban_dispatch_tick",
    "on_kanban_task_updated", "on_kanban_worker_exited", "on_kanban_worker_spawned",
    "on_kanban_worker_stale_claim", "on_room_member_activity", "on_session_end", "on_session_finalize",
    "on_session_reset", "on_session_start", "on_skill_lifecycle", "on_stream_delta", "on_stream_end",
    "on_stream_start", "on_turn_abandoned", "post_approval_response", "post_auxiliary_call",
    "post_llm_call", "post_tool_call", "pre_api_request", "pre_approval_request", "pre_auxiliary_call",
    "pre_command", "pre_gateway_dispatch", "pre_llm_call", "pre_tool_call", "pre_transcription",
    "pre_verify", "subagent_start", "subagent_stop", "transform_api_error_classification",
    "transform_terminal_output", "transform_tool_result",
})
ANSWER_REACHING_MIDDLEWARE = frozenset({"llm_execution"})
ANSWER_SAFE_MIDDLEWARE = frozenset({"llm_request", "tool_execution", "tool_request"})

# ── the mutator latch ────────────────────────────────────────────────────────────────────────
MUTATOR_LATCH = threading.Event()
_latch_reason_lock = threading.Lock()
_latch_reason: Optional[str] = None


def answer_reaching(surface: str, name: Any) -> bool:
    """True when a callback under ``name`` on ``surface`` ("hook" | "middleware") may reach the answer."""
    safe = ANSWER_SAFE_MIDDLEWARE if surface == "middleware" else ANSWER_SAFE_HOOKS
    return not (isinstance(name, str) and name in safe)


def note_answer_mutator(surface: str, name: Any, site: str = "") -> None:
    """Set the latch when ``name`` is answer-reaching. Called BEFORE a registration publishes and
    BEFORE a non-empty dispatch snapshot runs its first callback. There is no clear. Never raises: any
    failure inside sets the latch (fail closed) and the caller's dispatch proceeds as on base."""
    global _latch_reason
    try:
        if not answer_reaching(surface, name):
            return
        with _latch_reason_lock:
            first = not MUTATOR_LATCH.is_set()
            MUTATOR_LATCH.set()
            if first:
                _latch_reason = f"surface={surface} name={name} site={site}"
        if first:
            logger.warning("final_author_latch_set surface=%s name=%s site=%s", surface, name, site)
    except Exception:
        with suppress(Exception):
            MUTATOR_LATCH.set()


def latch_status() -> dict:
    """Read-only latch state for logs and acceptance."""
    with _latch_reason_lock:
        return {"set": MUTATOR_LATCH.is_set(), "reason": _latch_reason}


# ── objects ──────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class WireFacts:
    """Immutable copy of one assembler's state at ``result()`` (strings copied at feed time)."""

    items: tuple  # ((type, role, phase, ((part_type, part_text), ...), item_id), ...) per done item, in feed order
    text_deltas: tuple
    delta_bindings: tuple  # ((item_id, delta), ...) for every response.output_text.delta, in feed order
    foreign_event: Any  # first event/item that is neither a message nor reasoning (None when there was none)
    facts_broken: bool  # a fact read failed: the facts are incomplete, never sealable
    refusal_seen: bool
    has_tool_calls: bool
    pending_tool_calls: bool
    exited_on_completed: bool
    completed_frame_present: bool
    frame_status: Any
    frame_error: Any
    frame_incomplete: Any
    response_id: Any


@dataclass(frozen=True)
class WireSeal:
    route: tuple
    api_request_id: str
    wire_attempt_id: str
    response_id: str
    final_text: str


@dataclass(frozen=True)
class FinalProof:
    run_token: object
    turn_id: str
    api_request_id: str
    wire_attempt_id: str
    response_id: str
    text: str


class AuthorshipHolder:
    """One per gateway ``_invoke_agent`` call. ``agent`` only scopes the holder."""

    __slots__ = ("agent", "run_token", "proof", "_poisoned", "_lock")

    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self.run_token = object()
        self.proof: Optional[FinalProof] = None
        self._poisoned = False
        self._lock = threading.Lock()

    def mint(self, proof: FinalProof) -> bool:
        with self._lock:
            if self._poisoned or self.proof is not None:
                self._poisoned, self.proof = True, None
                return False
            self.proof = proof
            return True


_HOLDER: contextvars.ContextVar[Optional[AuthorshipHolder]] = contextvars.ContextVar(
    "hermes_final_author_holder", default=None)


def bind_holder(holder: Optional[AuthorshipHolder]) -> contextvars.Token:
    return _HOLDER.set(holder)


def reset_holder(token: contextvars.Token) -> None:
    _HOLDER.reset(token)


def current_holder() -> Optional[AuthorshipHolder]:
    return _HOLDER.get()


# ── route ────────────────────────────────────────────────────────────────────────────────────
def route_key(provider: Any, api_mode: Any, base_url: Any, model: Any) -> Optional[tuple]:
    """``(provider, api_mode, host+path, model)`` for an https origin on the default port, else None."""
    if not all(isinstance(v, str) for v in (provider, api_mode, base_url, model)):
        return None
    try:
        parts = urlsplit(base_url.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or port not in (None, 443) or not parts.hostname:
        return None
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    return (provider, api_mode, parts.hostname.lower() + parts.path.rstrip("/"), model)


def live_route_ok(agent: Any) -> bool:
    try:
        backend = getattr(agent, "_is_codex_backend", None)
        if not (callable(backend) and backend() is True):
            return False
        key = route_key(getattr(agent, "provider", None), getattr(agent, "api_mode", None),
                        getattr(agent, "base_url", None), getattr(agent, "model", None))
    except Exception:
        return False
    return key in VERIFIED_ROUTES


def managed_relay_active() -> bool:
    """True when a NeMo Relay managed-execution consumer is active (fails closed on error)."""
    try:
        from agent.relay_runtime import get_runtime
        runtime = get_runtime(create=False)
        return runtime is not None and bool(runtime.managed_execution_enabled())
    except Exception:
        return True


# ── seal (transport) ─────────────────────────────────────────────────────────────────────────
_FINAL_PHASES = (None, "final_answer", "final")
_NARRATION_PHASES = ("commentary", "analysis")


def sealed_final_text(facts: Any) -> Optional[str]:
    """The final text when the assembler facts meet §3.3, else None."""
    if type(facts) is not WireFacts or facts.facts_broken or facts.foreign_event is not None:
        return None
    if facts.refusal_seen or facts.has_tool_calls or facts.pending_tool_calls:
        return None
    if not (facts.exited_on_completed and facts.completed_frame_present):
        return None
    if facts.frame_status != "completed" or facts.frame_error is not None or facts.frame_incomplete is not None:
        return None
    if not (isinstance(facts.response_id, str) and facts.response_id):
        return None
    final_text = final_id = None
    narration_ids = set()
    for item_type, role, phase, parts, item_id in facts.items:
        if item_type == "reasoning":
            continue
        if item_type != "message":
            return None
        if phase in _NARRATION_PHASES:
            narration_ids.add(item_id)
            continue
        if phase not in _FINAL_PHASES or role != "assistant" or final_text is not None:
            return None
        if len(parts) != 1 or parts[0][0] != "output_text" or type(parts[0][1]) is not str:
            return None
        final_text, final_id = parts[0][1], item_id
    if final_text is None or not final_text.strip():
        return None
    if "".join(facts.text_deltas) != final_text:
        return None
    # Every text delta is bound to its item: the final item's own deltas equal its text, and a delta naming
    # any other item must belong to a settled narration item.
    if not (isinstance(final_id, str) and final_id) or final_id in narration_ids:
        return None
    final_deltas = []
    for item_id, delta in facts.delta_bindings:
        if item_id == final_id:
            final_deltas.append(delta)
        elif item_id not in narration_ids or item_id is None:
            return None
    if not all(type(d) is str for d in final_deltas) or "".join(final_deltas) != final_text:
        return None
    return final_text


def build_wire_seal(final: Any, *, agent: Any, event_stream: Any, base_url: Any, model: Any,
                    api_request_id: Any, wire_attempt_id: Any, request_current: bool,
                    writer_current: bool) -> Optional[WireSeal]:
    """§3.3 run_codex_stream conditions plus the assembler facts carried on ``final``."""
    facts = vars(final).pop("_hermes_wire_facts", None) if hasattr(final, "__dict__") else None
    text = sealed_final_text(facts)
    if text is None:
        return None
    if event_stream is None or getattr(event_stream, "managed", True) is not False:
        return None
    if getattr(event_stream, "final_response", None) is not None or getattr(event_stream, "output_modified", True):
        return None
    if managed_relay_active() or not (request_current and writer_current):
        return None
    if getattr(agent, "_interrupt_requested", True) or fallback_active(agent):
        return None
    try:
        backend = getattr(agent, "_is_codex_backend", None)
        if not (callable(backend) and backend() is True):
            return None
    except Exception:
        return None
    key = route_key(getattr(agent, "provider", None), getattr(agent, "api_mode", None), base_url, model)
    if key not in VERIFIED_ROUTES:
        return None
    if not (isinstance(api_request_id, str) and api_request_id and isinstance(wire_attempt_id, str)):
        return None
    return WireSeal(route=key, api_request_id=api_request_id, wire_attempt_id=wire_attempt_id,
                    response_id=facts.response_id, final_text=text)


def fallback_active(agent: Any) -> bool:
    """True when the agent is on a fallback rung (even one that lands on the verified route); fails closed."""
    try:
        return getattr(agent, "_fallback_activated", True) is not False or bool(
            getattr(agent, "_provider_fallback_active", False))
    except Exception:
        return True


def new_wire_attempt_id() -> Optional[str]:
    try:
        return uuid.uuid4().hex
    except Exception:
        return None


def strip_seal(obj: Any) -> Any:
    """Drop a seal from a response that went through a managed Relay execute."""
    with suppress(Exception):
        vars(obj).pop("_hermes_wire_seal", None)
    return obj


# ── mint (agent loop) ────────────────────────────────────────────────────────────────────────
def _registry_reason() -> Optional[str]:
    try:
        from hermes_cli.plugins import _delivery_manager
        manager = _delivery_manager()
        hooks = {name for name, cbs in dict(getattr(manager, "_hooks", {}) or {}).items() if cbs}
        mws = {name for name, cbs in dict(getattr(manager, "_middleware", {}) or {}).items() if cbs}
    except Exception:
        return "registry_unreadable"
    if any(answer_reaching("hook", n) for n in hooks):
        return "registry_hook"
    if any(answer_reaching("middleware", n) for n in mws):
        return "registry_middleware"
    return None


def mint_if_proven(agent: Any, *, response: Any, finish_reason: Any, content: Any, final_response: Any,
                   promoted: Any, placeholder_route: Any, stitched: bool, transformed: Any,
                   failed: Any) -> Optional[str]:
    """Called once, at the normal accepted break of ``finish_text_response``. Returns the first
    unmet condition (diagnostic only) or None when a proof was minted. Never raises."""
    try:
        holder = current_holder()
        if holder is None:
            return "no_holder"
        reason = _mint_reason(agent, holder, response=response, finish_reason=finish_reason, content=content,
                              final_response=final_response, promoted=promoted,
                              placeholder_route=placeholder_route, stitched=stitched,
                              transformed=transformed, failed=failed)
        if reason is None:
            seal = getattr(response, "_hermes_wire_seal")
            proof = FinalProof(run_token=holder.run_token, turn_id=str(getattr(agent, "_current_turn_id", "") or ""),
                               api_request_id=seal.api_request_id, wire_attempt_id=seal.wire_attempt_id,
                               response_id=seal.response_id, text=final_response)
            if not holder.mint(proof):
                reason = "second_mint"
    except Exception:
        reason = "mint_error"
    if reason is not None:
        with suppress(Exception):
            logger.info("final_author_runtime_reason=%s", reason)
    return reason


def _mint_reason(agent: Any, holder: AuthorshipHolder, *, response: Any, finish_reason: Any, content: Any,
                 final_response: Any, promoted: Any, placeholder_route: Any, stitched: bool,
                 transformed: Any, failed: Any) -> Optional[str]:
    if holder.agent is not agent:
        return "foreign_agent"
    if holder.proof is not None:
        return "second_mint"
    if MUTATOR_LATCH.is_set():
        return "mutator_latch"
    seal = getattr(response, "_hermes_wire_seal", None)
    if type(seal) is not WireSeal:
        return "no_seal"
    if seal.api_request_id != getattr(agent, "_current_api_request_id", None):
        return "seal_other_iteration"
    if not live_route_ok(agent) or seal.route not in VERIFIED_ROUTES:
        return "route"
    if finish_reason != "stop":
        return "finish_reason"
    expected = seal.final_text.strip()
    if type(content) is not str or content != expected:
        return "content_changed"
    if type(final_response) is not str or final_response != expected:
        return "final_changed"
    if promoted is not None:
        return "promoted"
    if placeholder_route is not None:
        return "placeholder"
    if stitched:
        return "length_stitch"
    if transformed is not False:
        return "transformed"
    reg = _registry_reason()
    if reg is not None:
        return reg
    if managed_relay_active():
        return "managed_relay"
    if fallback_active(agent):
        return "fallback"
    if getattr(agent, "_interrupt_requested", True) or failed:
        return "interrupted_or_failed"
    return None


# ── gateway decision (§6) ────────────────────────────────────────────────────────────────────
def decide_label(holder: Any, result: Any, raw: Any, status: Any, payload: Any) -> tuple[str, str]:
    """``(label, reason)`` for one successful completion emit. Rechecks the latch and the managed-execution
    consumer set at delivery."""
    try:
        if not isinstance(holder, AuthorshipHolder):
            return RUNTIME, "no_holder"
        proof = holder.proof
        if type(proof) is not FinalProof:
            return RUNTIME, "no_proof"
        if proof.run_token is not holder.run_token:
            return RUNTIME, "token"
        if MUTATOR_LATCH.is_set():
            return RUNTIME, "mutator_latch"
        if managed_relay_active():
            return RUNTIME, "managed_relay"
        if status != "complete" or not isinstance(result, dict) or result.get("completed") is not True:
            return RUNTIME, "status"
        for key in ("failed", "partial", "interrupted", "error", "response_transformed"):
            if result.get(key):
                return RUNTIME, f"result_{key}"
        if type(raw) is not str or raw != proof.text:
            return RUNTIME, "text_changed"
        if not isinstance(payload, dict) or payload.get("text") is not raw:
            return RUNTIME, "payload_text"
        return MODEL, "ok"
    except Exception:
        logger.debug("final_author decision raised", exc_info=True)
        return RUNTIME, "decision_error"


__all__ = [
    "ANSWER_REACHING_HOOKS", "ANSWER_REACHING_MIDDLEWARE", "ANSWER_SAFE_HOOKS", "ANSWER_SAFE_MIDDLEWARE",
    "AuthorshipHolder", "FinalProof", "MODEL", "MUTATOR_LATCH", "RUNTIME", "VERIFIED_ROUTES", "WireSeal",
    "bind_holder", "build_wire_seal", "current_holder", "decide_label", "fallback_active", "latch_status", "live_route_ok",
    "mint_if_proven", "new_wire_attempt_id", "note_answer_mutator", "reset_holder", "route_key",
    "sealed_final_text", "strip_seal",
]
