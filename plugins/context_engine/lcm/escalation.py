"""Three-level summarization escalation.

Level 1 (Normal):    LLM summary preserving details
Level 2 (Aggressive): LLM bullet-point summary at half the token budget
Level 3 (Fallback):   Deterministic truncation — no LLM, guaranteed convergence

Each level checks if Tokens(summary) < Tokens(source). If not, escalates.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import tokens as _token_module
from .model_routing import apply_lcm_model_route
from .tokens import count_tokens

logger = logging.getLogger(__name__)


# Smallest output cap sent on a summary or condensation call. Thinking counts toward the cap, and Anthropic's
# guidance for Claude 5.6 asks for at least 16,000 on a summary. Measured on claude-sonnet-5-6 (the
# ``compression`` route), 2026-12-28 15:26 to 12-29 10:15 PST: 5 summaries were cut off, at caps of 9,536 to
# 14,154. It is a cap, not a target: the prompt still asks for ``token_budget`` tokens.
SUMMARY_MIN_MAX_TOKENS = 16_000


# Strip inline reasoning blocks emitted by thinking models (MiniMax-M2.7,
# GLM-5.1, Qwen QwQ, DeepSeek R1, etc.) before persisting summary text.
# Without this, the reasoning content — which often quotes the summarizer
# system prompt verbatim — gets stored as the summary and later confuses
# lcm_expand_query, which feeds the summary back to the model as context.
# Tags mirror the set handled in hermes-agent run_agent.py.
_THINK_BLOCK_RE = re.compile(
    r"<(?P<tag>think|thinking|reasoning|thought|REASONING_SCRATCHPAD)\s*>"
    r".*?"
    r"</(?P=tag)\s*>",
    re.IGNORECASE | re.DOTALL,
)

# Matches the *start* of a reasoning block with no required close. Applied to
# text after closed <think>...</think> pairs have been stripped: if what
# remains still begins with a reasoning marker, the model emitted an *unclosed*
# block (typically because it ran into max_tokens before the closing tag), and
# the leftover raw reasoning must not be persisted as the summary. Covers the
# angle-tag family plus pipe-delimited (<|think|>), bracket ([think]), and
# prose-header (``Thinking Process:`` / ``Chain of thought:``) shapes.
_REASONING_START_RE = re.compile(
    r"^\s*(?:"
    r"<\s*(?:think|thinking|reasoning|thought|REASONING_SCRATCHPAD)(?:\s[^>]*)?>"
    r"|<\|\s*(?:start_of_)?(?:think|thinking|reasoning|thought)\s*\|>"
    r"|\[\s*(?:think|thinking|reasoning|thought)\s*\]"
    r"|(?:#{1,6}\s*)?(?:thinking|reasoning|thought)\s+process\s*:"
    r"|(?:#{1,6}\s*)?chain[-\s]+of[-\s]+thought\s*:"
    r")",
    re.IGNORECASE,
)

_DEFAULT_ROUTE_KEY = "<task-default>"


@dataclass
class SummaryCircuitBreaker:
    """In-process circuit breaker for summary model routes.

    The breaker is intentionally small and process-local. It prevents a hot
    compression loop from repeatedly hitting a failing auxiliary route while
    preserving deterministic L3 truncation as the final convergence fallback.
    """

    failure_threshold: int = 2
    cooldown_seconds: int = 300
    _failures: dict[str, int] = field(default_factory=dict)
    _open_until: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(
        default_factory=threading.Lock,
        repr=False,
        compare=False,
    )

    def _key(self, model: str | None) -> str:
        return (model or "").strip() or _DEFAULT_ROUTE_KEY

    def allows(self, model: str | None, *, now: float | None = None) -> bool:
        key = self._key(model)
        current_time = time.monotonic() if now is None else now
        with self._lock:
            opened_until = self._open_until.get(key, 0.0)
            if opened_until <= current_time:
                if key in self._open_until:
                    self._open_until.pop(key, None)
                return True
            return False

    def record_success(self, model: str | None) -> None:
        key = self._key(model)
        with self._lock:
            self._failures.pop(key, None)
            self._open_until.pop(key, None)

    def record_failure(self, model: str | None, *, now: float | None = None) -> None:
        key = self._key(model)
        with self._lock:
            failures = self._failures.get(key, 0) + 1
            self._failures[key] = failures
            threshold = max(1, int(self.failure_threshold or 1))
            if failures >= threshold:
                current_time = time.monotonic() if now is None else now
                cooldown = max(0, int(self.cooldown_seconds or 0))
                self._open_until[key] = current_time + cooldown
                logger.warning(
                    "LCM summary route circuit opened for %s after %d failure(s); cooldown=%ss",
                    key,
                    failures,
                    cooldown,
                )


@dataclass
class SummarySpendGuard:
    """In-process sliding-window rate limiter for summarizer calls.

    The circuit breaker reacts to *failures*. This guards the orthogonal case:
    a pathologically looping compaction that succeeds every time but burns
    auxiliary-model spend without bound. When the call budget for the window is
    exhausted it opens a backoff during which the escalation path falls back to
    deterministic L3 truncation (no spend, still converges). A forced/manual
    compaction calls clear() so operator-driven repair is never blocked.
    """

    max_calls: int = 24
    window_seconds: float = 600.0
    backoff_seconds: float = 1800.0
    _calls: list[float] = field(default_factory=list)
    _backoff_until: float = 0.0
    _lock: threading.Lock = field(
        default_factory=threading.Lock,
        repr=False,
        compare=False,
    )

    def _prune(self, current_time: float) -> None:
        cutoff = current_time - self.window_seconds
        if self._calls and self._calls[0] < cutoff:
            self._calls = [t for t in self._calls if t >= cutoff]

    def allows(self, *, now: float | None = None) -> bool:
        if self.max_calls <= 0:
            return True
        current_time = time.monotonic() if now is None else now
        with self._lock:
            if current_time < self._backoff_until:
                return False
            self._prune(current_time)
            return len(self._calls) < self.max_calls

    def remaining(self, *, now: float | None = None) -> int | None:
        """Calls left in the current window; None when the guard is disabled."""
        if self.max_calls <= 0:
            return None
        current_time = time.monotonic() if now is None else now
        with self._lock:
            if current_time < self._backoff_until:
                return 0
            self._prune(current_time)
            return max(0, self.max_calls - len(self._calls))

    def try_record_call(self, *, now: float | None = None) -> bool:
        """Atomically reserve one provider call if the budget allows it."""
        if self.max_calls <= 0:
            return True
        current_time = time.monotonic() if now is None else now
        with self._lock:
            if current_time < self._backoff_until:
                return False
            self._prune(current_time)
            if len(self._calls) >= self.max_calls:
                return False
            self._record_call_locked(current_time)
            return True

    def _record_call_locked(self, current_time: float) -> None:
        self._calls.append(current_time)
        if len(self._calls) >= self.max_calls and self._backoff_until <= current_time:
            self._backoff_until = current_time + max(0.0, self.backoff_seconds)
            # Backoff is the penalty; start the window fresh so the guard allows
            # again once it elapses rather than double-blocking on the old count.
            self._calls.clear()
            logger.warning(
                "LCM summary spend guard tripped: %d calls within %ss; "
                "backing off summarizer for %ss (deterministic fallback active)",
                self.max_calls,
                self.window_seconds,
                self.backoff_seconds,
            )

    def record_call(self, *, now: float | None = None) -> None:
        if self.max_calls <= 0:
            return
        current_time = time.monotonic() if now is None else now
        with self._lock:
            self._prune(current_time)
            self._record_call_locked(current_time)

    def clear(self) -> None:
        with self._lock:
            self._calls.clear()
            self._backoff_until = 0.0


class SummaryRefusedError(RuntimeError):
    """The summary model's safeguards refused this prompt.

    Deterministic for that segment on that model: re-sending it only buys
    another cold prefill and another refusal (t_6c01fd8e).
    """


class SummaryTruncatedError(RuntimeError):
    """The reply stopped at the output cap (``finish_reason=length``), so the summary is partial (t_beec42bd).

    Storing it would silently drop the end of the segment, the rule the core compressor has in
    ``_response_finish_reason(response) == "length"``. About this segment's size, not the route: it
    never counts toward the summary-route circuit.
    """


# claude-bpx#394 returns 400 invalid_request_error code=safeguard_refusal; the
# pre-#394 bridge returned a 500 carrying Claude Code's refusal text.
_SAFEGUARD_REFUSAL_MARKERS = ("safeguard_refusal", "safeguards flagged this")


class SummaryRelayDrainingError(RuntimeError):
    """The summary route's relay is draining for a deploy (503
    ``draining-for-deploy``) and stayed so past the auxiliary client's wait.

    About the relay, not the route or the content: it never counts toward the
    summary-route circuit, and it propagates instead of escalating to L2 (same
    relay) or committing an L3 truncation (t_0c8c3203).
    """


def _is_relay_drain(exc: BaseException) -> bool:
    try:
        from agent.error_classifier import is_relay_same_route_wait
    except Exception:  # vendored plugin running outside the fork
        return False
    # A lane door 503 (hop front, t_ee435256) is about the relays too: same handling.
    return isinstance(exc, Exception) and is_relay_same_route_wait(exc)


def _is_safeguard_refusal(exc: BaseException) -> bool:
    if getattr(exc, "code", None) == "safeguard_refusal":
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _SAFEGUARD_REFUSAL_MARKERS)


class SummaryRefusalLatch:
    """Process-wide memory of (summary route, segment) pairs a model refused.

    Keyed on a hash of the segment text, so L1/L2 prompts and later compaction
    passes over the same segment all skip the refusing route, while other
    segments and other routes are unaffected. Bounded LRU.

    Entries expire after ``ttl_seconds``: safeguard classifiers are broad and
    change over time, and a single misfire must not pin a segment to lossy L3
    truncation for the life of the process. Callers key the route on its
    *resolved* identity (``_summary_route_key``), not the configured alias, so
    a /model switch or config change naturally stops matching the old entry.
    """

    def __init__(self, max_entries: int = 1024, ttl_seconds: float = 3600.0) -> None:
        self._max_entries = max(1, int(max_entries))
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._refused: "OrderedDict[tuple[str, str], float]" = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def _key(model: str | None, segment_key: str) -> tuple[str, str]:
        return ((model or "").strip() or _DEFAULT_ROUTE_KEY, segment_key)

    def remaining(self, model: str | None, segment_key: str) -> float:
        """Seconds until the latch for this pair expires; 0.0 when not latched."""
        key = self._key(model, segment_key)
        now = time.monotonic()
        with self._lock:
            expires_at = self._refused.get(key)
            if expires_at is None:
                return 0.0
            if expires_at <= now:
                del self._refused[key]
                return 0.0
            self._refused.move_to_end(key)
            return expires_at - now

    def is_refused(self, model: str | None, segment_key: str) -> bool:
        return self.remaining(model, segment_key) > 0.0

    def record(self, model: str | None, segment_key: str) -> None:
        key = self._key(model, segment_key)
        with self._lock:
            self._refused[key] = time.monotonic() + self._ttl_seconds
            self._refused.move_to_end(key)
            while len(self._refused) > self._max_entries:
                self._refused.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._refused.clear()


def _summary_route_key(model: str | None) -> str:
    """Resolved identity of the summary route ``model`` selects right now.

    The configured value is an alias: an empty model means "the compression
    task default", which ``call_llm`` resolves from ``auxiliary.compression``
    config or, under ``auto``, from the live main runtime (it follows /model).
    A model-only override likewise inherits the task provider. Latching on the
    alias would keep a refusal pinned after the route is re-pointed at a model
    that accepts the segment, so resolve provider/model/base_url the same way
    ``call_llm`` does and key on that, including the endpoint an ``auto`` or
    bare ``custom`` route inherits from the main runtime. Falls back to the
    alias on any error.
    """
    alias = (model or "").strip()
    resolved = _resolve_summary_route(alias)
    if resolved is None:
        return alias or _DEFAULT_ROUTE_KEY
    label, _effective, resolved_model, base_url = resolved
    return f"{alias or _DEFAULT_ROUTE_KEY}=>{label}|{resolved_model}|{base_url.rstrip('/').lower()}"


def _resolve_summary_route(alias: str) -> tuple[str, str, str, str] | None:
    """Resolve ``alias`` the way ``call_llm`` will for the compression task.

    Returns ``(provider_label, effective_provider, model, base_url)`` where
    ``provider_label`` is ``auto>{main}`` under ``auto`` and
    ``effective_provider`` is the provider the request is actually sent to
    (the live main provider under ``auto``). ``None`` when resolution fails.
    """
    try:
        from agent import auxiliary_client as aux

        from .model_routing import parse_lcm_model_override

        route = parse_lcm_model_override(alias)
        provider, resolved_model, base_url, _key, _mode = aux._resolve_task_provider_model(
            "compression",
            provider=route.provider,
            model=route.model or None,
        )
        provider = (provider or "").strip().lower()
        resolved_model = (resolved_model or "").strip()
        base_url = (base_url or "").strip()
        inherits_endpoint = provider in ("", "auto", "custom")
        label = effective = provider
        if provider in ("", "auto"):
            main_provider = (aux._read_main_provider() or "").strip().lower()
            label = f"auto>{main_provider}" if main_provider else "auto"
            effective = main_provider
        if not resolved_model:
            resolved_model = (aux._read_main_model_for_aux() or "").strip()
        if not base_url and inherits_endpoint:
            # ``auto`` sends to the live main runtime endpoint
            # (``_resolve_auto_route``); a bare ``custom`` uses the main
            # endpoint too. Two sessions on the same model name behind
            # different endpoints must not share a latch (t_f03a8117).
            base_url = (aux._read_main_base_url() or "").strip()
        return label, effective, resolved_model, base_url
    except Exception:
        logger.debug("LCM summary route resolution failed for %r", alias, exc_info=True)
        return None


# t_5e0ae3b8: gemini-bridge drops the tail of prompts over ~200k chars.
_GEMINI_BRIDGE_MAX_PROMPT_CHARS = 200_000


def _summary_route_is_gemini_bridge(model: str | None) -> bool:
    """True when ``model`` resolves to the gemini-bridge provider.

    Keyed on the resolved provider, not the model name: a ``gemini-*`` model on
    native Google or OpenRouter is not the bridge, and the empty task-default
    route can still resolve to the bridge via ``auxiliary.compression`` or the
    inherited main runtime (Prism a00c37d401fe / 4b75a60a0981 / 2e479b0e7f98).
    """
    try:
        from agent.fork_ext.gemini_bridge_claims import is_gemini_bridge
    except Exception:  # host without the fork's bridge registry
        return False

    alias = (model or "").strip()
    resolved = _resolve_summary_route(alias)
    if resolved is not None:
        return is_gemini_bridge(resolved[1])
    from .model_routing import parse_lcm_model_override

    return is_gemini_bridge(parse_lcm_model_override(alias).provider)


def _is_gemini_bridge_provider(provider: str | None) -> bool:
    try:
        from agent.fork_ext.gemini_bridge_claims import is_gemini_bridge
    except Exception:  # host without the fork's bridge registry
        return False
    return is_gemini_bridge(provider)


_SUMMARY_REFUSALS = SummaryRefusalLatch()


def _segment_key(text: str, focus_topic: str = "", custom_instructions: str = "") -> str:
    """Refusal-latch identity of one summary request (t_bf18e600).

    Every model-visible input, not just the segment: a corrected focus topic or
    custom instructions is a different request and must be sent.
    """
    identity = json.dumps(
        [text or "", focus_topic or "", custom_instructions or ""],
        ensure_ascii=False,
    )
    return hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest()


def _strip_reasoning_blocks(text: str) -> str:
    """Remove <think>/<thinking>/<reasoning>/<thought>/<REASONING_SCRATCHPAD>
    blocks from ``text``. Idempotent and safe on text without any tags."""
    if not text or "<" not in text:
        return text
    return _THINK_BLOCK_RE.sub("", text)


def _sanitize_reasoning_summary(text: str) -> str:
    """Return a summary safe to persist, or ``""`` when the model returned only
    reasoning.

    ``_strip_reasoning_blocks`` removes *closed* ``<think>...</think>`` pairs,
    but a reasoning model that runs into ``max_tokens`` before emitting the
    closing tag leaves an *unclosed* block the paired-tag regex cannot match.
    The leftover raw reasoning — which often quotes the summarizer system prompt
    verbatim — would then be accepted as the summary purely because it is shorter
    than the source. When the stripped remainder is empty, or still begins with
    an (unclosed) reasoning marker, treat the result as unusable and return
    ``""`` so the caller escalates to the next model / L2 / deterministic
    fallback instead of persisting reasoning as the summary.
    """
    if not isinstance(text, str):
        return ""
    stripped = _strip_reasoning_blocks(text).strip()
    if not stripped or _REASONING_START_RE.match(stripped):
        return ""
    return stripped


# t_cdf67f57: a safeguard interruption can also come back as an ordinary
# finish_reason=stop reply in which the model talks ABOUT the interruption
# instead of summarizing (LCM node 946 on claude-sonnet-5-5, 2/2 replays, ~140
# tokens against a 12,000 budget): "Understood. I won't redo that summary, even
# in a different wording. I can't tell which part tripped the classifier...".
# It is shorter than the source, so the length gate alone accepts it. Both
# signals are required, never either alone: the reply's OWN first sentence
# (quoted spans removed, a bare "Understood."/"Okay." lead-in skipped) opens
# with first-person refusal phrasing or carries a safeguard tag, AND the reply
# is tiny relative to the requested budget. A summary that quotes or reports a
# refusal ('Assistant said "I cannot ..."') is third-person and not a refusal.
_META_REFUSAL_MAX_TOKENS_FLOOR = 256
_META_REFUSAL_BUDGET_FRACTION = 0.05
_META_REFUSAL_QUOTED_RE = re.compile(r'"[^"\n]*"|\u201c[^\u201d\n]*\u201d|`[^`\n]*`')
_META_REFUSAL_SENTENCE_RE = re.compile(r"(?<=[.!?;])\s+|\n+")
_META_REFUSAL_FIRST_PERSON_RE = re.compile(
    r"(?:(?:sorry|unfortunately|but|so|okay|ok|understood)[,.!]?\s+)*"
    r"I\s*(?:won't|will\s+not|can't|cannot|can\s+not|am\s+unable\s+to|'m\s+unable\s+to"
    r"|am\s+not\s+able\s+to|'m\s+not\s+able\s+to|shouldn't|must\s+decline\s+to)\s+"
    r"(?:\w+\s+){0,6}?(?:redo|re-?summari[sz]e|summari[sz]e|continue|reproduce|rewrite|"
    r"repeat|help\s+with|complete|provide|tell\s+which\s+part\s+(?:tripped|triggered))\b",
    re.IGNORECASE,
)
# Own voice only (Prism a4d4880f61e5 / bf2945f56ab0): anchored at the start of
# the reply's first sentence, subject ``safeguards`` bare or owned (``my`` /
# ``<model>'s``), object deictic (``this`` / ``my``). A third-person report
# ("The safeguards blocked the assistant's request; ...") is a summary.
_META_REFUSAL_TAG_RE = re.compile(
    r"\[cyber\]"
    r"|^(?:(?:sorry|unfortunately|but|so|okay|ok|understood)[,.!]?\s+)*"
    r"(?:my\s+|[\w.-]+'s\s+)?safeguards?\s+(?:flagged|blocked|interrupted)\s+(?:this|my)\b",
    re.IGNORECASE,
)


def _meta_refusal_own_first_sentence(text: str) -> str:
    """First sentence in the reply's own voice: quotes removed, bare acks skipped."""
    own = _META_REFUSAL_QUOTED_RE.sub(" ", text.replace("\u2019", "'"))
    for sentence in _META_REFUSAL_SENTENCE_RE.split(own):
        sentence = sentence.strip()
        if not sentence:
            continue
        if len(sentence.split()) <= 2 and not _META_REFUSAL_TAG_RE.search(sentence):
            continue  # "Understood." / "Okay." lead-in
        return sentence
    return ""


def _is_meta_refusal_reply(content: str, max_tokens: int) -> bool:
    """True when a finish_reason=stop reply is a safeguard meta-refusal, not a summary."""
    text = (content or "").strip()
    if not text:
        return False
    ceiling = max(_META_REFUSAL_MAX_TOKENS_FLOOR, int(max_tokens * _META_REFUSAL_BUDGET_FRACTION))
    if count_tokens(text) > ceiling:
        return False
    sentence = _meta_refusal_own_first_sentence(text)
    return bool(
        _META_REFUSAL_FIRST_PERSON_RE.match(sentence)
        or _META_REFUSAL_TAG_RE.search(sentence)
    )


def _summary_content(response) -> str:
    content = response.choices[0].message.content
    if not isinstance(content, str):
        content = str(content) if content else ""
    return content


def _summary_refusal_reason(response, max_tokens: int) -> Optional[str]:
    """Why a returned summary response is a refusal, or None when it is not."""
    finish_reason = getattr(response.choices[0], "finish_reason", None)
    if finish_reason in ("content_filter", "refusal"):
        return f"summary finished with {finish_reason}"
    sanitized = _sanitize_reasoning_summary(_summary_content(response))
    if sanitized and _is_meta_refusal_reply(sanitized, max_tokens):
        return "summary reply is a safeguard meta-refusal, not a summary: " + sanitized[:200]
    return None


def _summary_schema_failed(response) -> bool:
    return getattr(response.choices[0], "finish_reason", None) == "schema_enforcement_failed"


def _summary_cut_off(response) -> bool:
    """True when the reply holds summary text that stopped at the output cap."""
    finish_reason = getattr(response.choices[0], "finish_reason", None)
    return finish_reason == "length" and bool(_sanitize_reasoning_summary(_summary_content(response)))


def _call_llm_for_summary(prompt: str, max_tokens: int,
                           model: str = "", timeout: float | None = None,
                           route: dict | None = None) -> Optional[str]:
    """Call the Hermes auxiliary LLM for summarization.

    ``max_tokens`` is the summary's own budget; the call never sends less than
    ``SUMMARY_MIN_MAX_TOKENS``. Refusal detection keeps reading the budget.

    ``route`` pins ``call_llm`` kwargs (provider/model/base_url/...) from an
    ``auxiliary.compression.fallback_chain`` entry instead of ``model``.
    """
    output_cap = max(max_tokens, SUMMARY_MIN_MAX_TOKENS)
    try:
        from agent.auxiliary_client import call_llm
        from agent.conversation_compression_deadline import waiting_for_summary_model
        route_info: dict[str, str] = {}
        call_kwargs = {
            "task": "compression",
            "route_info": route_info,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
            "max_tokens": output_cap,
            # t_3494b652: the same classification labels call_llm's attempt row
            # outcome=refusal, so it agrees with the outcome=refusal line below.
            "response_validator": lambda r: (
                "refusal" if _summary_refusal_reason(r, max_tokens)
                else "truncated" if _summary_cut_off(r)
                else "schema_enforcement_failed" if _summary_schema_failed(r) else None
            ),
        }
        if route:
            # A complete route: never fill its missing endpoint/key from auxiliary.compression.
            from agent.auxiliary_task_config import authoritative_auxiliary_task
            call_kwargs.update(route, task=authoritative_auxiliary_task("compression"))
        else:
            apply_lcm_model_route(call_kwargs, model)
        if timeout is not None:
            call_kwargs["timeout"] = timeout
        with waiting_for_summary_model(route_info):
            response = call_llm(**call_kwargs)
        refusal = _summary_refusal_reason(response, max_tokens)
        if refusal:
            raise SummaryRefusedError(refusal)
        if _summary_cut_off(response):
            raise SummaryTruncatedError(f"finish_reason=length at max_tokens={output_cap}")
        if _summary_schema_failed(response):
            raise RuntimeError("finish_reason=schema_enforcement_failed")  # handled below like any failed call
        content = _summary_content(response)
        sanitized = _sanitize_reasoning_summary(content)
        if content.strip() and not sanitized:
            logger.warning(
                "LCM summary discarded reasoning-only output (model=%s); escalating",
                model or "<default>",
            )
        return sanitized
    except (SummaryRefusedError, SummaryTruncatedError):
        raise
    except Exception as e:
        if _is_relay_drain(e):
            raise SummaryRelayDrainingError(str(e)[:300]) from e
        if _is_safeguard_refusal(e):
            raise SummaryRefusedError(str(e)[:300]) from e
        logger.warning("LLM summarization failed: %s", e)
        return None


def _invoke_summary_llm(prompt: str, max_tokens: int, model: str = "", timeout: float | None = None,
                        route: dict | None = None) -> Optional[str]:
    kwargs = {"model": model} if model else {}
    if route:
        kwargs["route"] = route
    if timeout is not None:
        try:
            sig = inspect.signature(_call_llm_for_summary)
            if "timeout" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                kwargs["timeout"] = timeout
        except Exception:
            pass
    return _call_llm_for_summary(prompt, max_tokens, **kwargs)


def _normalized_focus_topic(focus_topic: str, max_chars: int = 160) -> str:
    """Return a single-line, bounded focus topic for prompt injection."""
    normalized = " ".join(str(focus_topic or "").split())
    if len(normalized) <= max_chars:
        return normalized
    return normalized[: max(0, max_chars - 1)].rstrip() + "…"


# Historical section headings — mirror upstream hermes-agent constants so that
# the summariser has consistent structural anchors for grouping stale content.
# These headings act as summariser guidance, not an enforced active-context
# contract: _assemble_context() passes node.summary through as ordinary content,
# so headings influence LLM attention rather than being hard reference-only
# markers.  The practical effect is that LLMs naturally down-weight content
# under "Historical" headings, but no code path enforces the boundary.
# (hermes-agent issue #9631: iterative compaction kept completed topics alive.
#  PR #44687 adds auto-derive focus topic; PR #44454 salvaged #44345/#41650
#  and introduced HISTORICAL_*_HEADING constants [8f8cad7ec / d5e2fbf24]
#  for structural demote of stale/completed topics.)
_HISTORICAL_HEADING_MARKERS = (
    "## Historical Task Snapshot",
    "## Historical In-Progress State",
    "## Historical Pending User Asks",
    "## Historical Remaining Work",
)


def _build_l1_focus_brief(focus_topic: str) -> str:
    """Build L1 focus guidance with explicit demote instructions for stale topics.

    Mirrors upstream hermes-agent PR #44687 (auto-derive focus topic) and
    PR #44454 (historical heading constants + stale-task demotion) to prevent
    iterative compaction from keeping completed topics alive and overriding
    the current active topic (issue #9631).
    """
    topic = _normalized_focus_topic(focus_topic)
    if not topic:
        return ""
    markers = " / ".join(f"'{m}'" for m in _HISTORICAL_HEADING_MARKERS)
    return (
        "Focus brief:\n"
        f"Primary focus: {topic}\n"
        "Preserve concrete decisions, constraints, files, commands, identifiers, and current state for this focus.\n"
        "Spend roughly 60-70% of the summary token budget on the focus when relevant.\n"
        "\n"
        "Demote old / completed topics:\n"
        "If the summary contains tasks, questions, or remaining work that are no longer active in the latest turns,\n"
        f"mark them under one of these historical headings: {markers}.\n"
        "Frame them as STALE context — the agent must NOT resume that work unless the latest user message\n"
        "explicitly asks for it. If fully resolved, reduce to a one-line bullet or omit.\n"
        "Exception: active blockers or handoff state should NOT be demoted even if they are absent from the\n"
        "latest turns. Keep blockers and pending handoffs outside historical headings so the agent can still act on them.\n"
    )


def _build_l2_focus_brief(focus_topic: str) -> str:
    """Build L2 focus guidance with explicit demote instructions for stale topics.

    Mirrors upstream hermes-agent PR #44687 (auto-focus) and PR #44454
    (historical heading constants + stale-task demotion).
    """
    topic = _normalized_focus_topic(focus_topic)
    if not topic:
        return ""
    markers = " / ".join(f"'{m}'" for m in _HISTORICAL_HEADING_MARKERS)
    return (
        "Focus brief:\n"
        f"Primary focus: {topic}\n"
        "Prefer bullets that preserve decisions, blockers, files, commands, identifiers, and current state for this focus.\n"
        "Keep other active tasks only when they are current blockers or handoff state.\n"
        "\n"
        "Demote old / completed topics:\n"
        f"Place non-current work under: {markers}.\n"
        "These sections are STALE — the agent must not act on them unless the latest user message explicitly\n"
        "requests it. Reduce resolved topics to one-liners or drop.\n"
        "Exception: active blockers and pending handoff state should NOT be demoted even when absent from recent\n"
        "turns. Keep them outside historical headings so the agent retains awareness of unresolved constraints.\n"
    )


def _summary_model_chain(primary_model: str = "", fallback_models: list[str] | tuple[str, ...] | None = None) -> list[str]:
    chain: list[str] = []
    for model in [primary_model, *(fallback_models or [])]:
        normalized = (model or "").strip()
        if normalized not in chain:
            chain.append(normalized)
    if not chain:
        chain.append("")
    return chain


# Fields of an ``auxiliary.compression.fallback_chain`` entry that pin the
# route ``call_llm`` sends to (same set the core compressor pins).
_REFUSAL_HOP_ROUTE_FIELDS = ("provider", "model", "base_url", "api_key", "api_mode", "timeout")


def _refusal_fallback_routes() -> list[dict]:
    """``auxiliary.compression.fallback_chain`` entries as ``call_llm`` kwargs.

    The refusal hop (t_04979f65): mirrors the core compressor's
    ``_compression_refusal_fallback_routes``. ``auto`` resolves to the live
    main runtime and is dropped when it is the compression primary.
    """
    try:
        from agent.auxiliary_client import resolve_task_fallback_chain

        chain = [entry for _i, entry in resolve_task_fallback_chain("compression")]
    except Exception:
        logger.debug("LCM refusal hop: compression fallback_chain unreadable", exc_info=True)
        return []
    routes: list[dict] = []
    for entry in chain:
        if not isinstance(entry, dict) or not entry.get("provider") or not entry.get("model"):
            continue
        routes.append({
            name: entry[name]
            for name in _REFUSAL_HOP_ROUTE_FIELDS
            if entry.get(name) not in (None, "")
        })
    return routes


def _refusal_route_label(route: dict) -> str:
    return f"{route.get('provider', '')}/{route.get('model', '')}"


def _refusal_route_key(route: dict) -> str:
    """Latch / breaker identity of a pinned fallback_chain route."""
    base_url = str(route.get("base_url") or "").rstrip("/").lower()
    return f"fallback_chain=>{str(route.get('provider') or '').lower()}|{route.get('model')}|{base_url}"


def _configured_route_identity(model: str) -> tuple[str, str] | None:
    resolved = _resolve_summary_route((model or "").strip())
    if resolved is None:
        return None
    return (resolved[1] or "").lower(), (resolved[2] or "").lower()


def _invoke_summary_llm_chain(
    prompt: str,
    max_tokens: int,
    *,
    model: str = "",
    fallback_models: list[str] | tuple[str, ...] | None = None,
    timeout: float | None = None,
    circuit_breaker: SummaryCircuitBreaker | None = None,
    spend_guard: "SummarySpendGuard | None" = None,
    accepts_result: Callable[[str], bool] | None = None,
    segment_key: str | None = None,
    refused_routes: list[str] | None = None,
    truncated_routes: list[str] | None = None,
) -> Optional[str]:
    chain = _summary_model_chain(model, fallback_models)
    refused = refused_routes if refused_routes is not None else []
    truncated = truncated_routes if truncated_routes is not None else []
    # (configured model alias, pinned fallback_chain route or None)
    candidates: list[tuple[str, dict | None]] = [(m, None) for m in chain]
    skipped = 0
    drained: SummaryRelayDrainingError | None = None
    refused_here = False
    hopped = False
    index = 0
    while True:
        if index >= len(candidates):
            # t_04979f65: every configured route refused (or is latched for)
            # this segment. Hop once through auxiliary.compression.fallback_chain
            # (the declared non-Claude summary routes) before giving up, the
            # same place the core compressor re-sends a refused segment.
            if hopped or not refused_here:
                break
            hopped = True
            tried = {_configured_route_identity(m) for m in chain}
            extra = [
                ("", route)
                for route in _refusal_fallback_routes()
                if (str(route["provider"]).lower(), str(route["model"]).lower()) not in tried
            ]
            if not extra:
                break
            logger.warning(
                "LCM summary refused on every configured route; hopping to "
                "auxiliary.compression.fallback_chain: %s",
                ", ".join(_refusal_route_label(r) for _m, r in extra),
            )
            candidates.extend(extra)
        candidate_model, route = candidates[index]
        index += 1
        label = _refusal_route_label(route) if route else (candidate_model or _DEFAULT_ROUTE_KEY)
        breaker_key = _refusal_route_key(route) if route else candidate_model
        # t_5e0ae3b8: gemini-bridge currently drops the tail of prompts over
        # ~200k chars. Never accept a partial-transcript "summary" from that
        # route; try luna/another configured route, then deterministic fallback.
        if len(prompt) > _GEMINI_BRIDGE_MAX_PROMPT_CHARS and (
            _is_gemini_bridge_provider(route.get("provider"))
            if route
            else _summary_route_is_gemini_bridge(candidate_model)
        ):
            logger.warning(
                "LCM summary skipping %s for >200k-char prompt: gemini-bridge "
                "may truncate its tail (t_5e0ae3b8)",
                label,
            )
            continue
        if segment_key:
            route_key = _refusal_route_key(route) if route else _summary_route_key(candidate_model)
        else:
            route_key = ""
        latched_for = _SUMMARY_REFUSALS.remaining(route_key, segment_key) if segment_key else 0.0
        if latched_for > 0.0:
            refused_here = True
            refused.append(label)
            logger.warning(
                "LCM summary route %s skipped: it refused this segment; latch "
                "expires in %.0fs",
                route_key,
                latched_for,
            )
            continue
        if circuit_breaker is not None and not circuit_breaker.allows(breaker_key):
            if route is None:
                skipped += 1
            logger.warning(
                "LCM summary route skipped by open circuit: %s",
                label,
            )
            continue
        # Check the spend guard per-route so a mid-chain trip stops the
        # remaining fallbacks instead of over-spending by up to len(chain)-1.
        if spend_guard is not None and not spend_guard.try_record_call():
            logger.warning(
                "LCM summary spend guard active; skipping LLM summarization and "
                "deferring to deterministic fallback"
            )
            break
        try:
            result = _invoke_summary_llm(
                prompt,
                max_tokens,
                model=candidate_model,
                timeout=timeout,
                route=route,
            )
        except SummaryRefusedError as exc:
            # About the content, not the route: latch the pair instead of
            # tripping the breaker, so other segments keep summarizing here.
            logger.warning(
                "LCM summary outcome=refusal provider_route=%s model=%s; "
                "skipping this segment on that route: %s",
                route_key, label if route else (candidate_model or "<default>"),
                exc,
            )
            refused_here = True
            refused.append(label)
            if segment_key:
                _SUMMARY_REFUSALS.record(route_key, segment_key)
            continue
        except SummaryTruncatedError as exc:
            logger.warning("LCM summary outcome=truncated model=%s; partial summary not stored: %s", label, exc)
            truncated.append(label)
            continue
        except SummaryRelayDrainingError as exc:
            # Not a route failure: no breaker tick. Another chain model may
            # sit on a different relay, so keep walking.
            logger.warning(
                "LCM summary route %s: relay draining for deploy; not counted "
                "toward the circuit: %s",
                label,
                exc,
            )
            drained = exc
            continue
        except Exception as exc:
            logger.warning("LLM summarization failed: %s", exc)
            result = None
        if result and (accepts_result is None or accepts_result(result)):
            if circuit_breaker is not None:
                circuit_breaker.record_success(breaker_key)
            return result
        if circuit_breaker is not None:
            circuit_breaker.record_failure(breaker_key)
    if skipped == len(chain):
        logger.warning("LCM summary fallback chain exhausted: all routes are temporarily open")
    if drained is not None:
        # Escalating would hit the same draining relay (L2) or commit a
        # truncation (L3); let the caller defer the compaction instead.
        raise drained
    return None


# PRD-8.3 Prong A — identifier-fidelity instruction. The block is ALWAYS on in
# production (default). The ONLY reason it is toggleable is the AC-5
# baseline-repro arm of the disambiguation campaign: to prove the K=2 bug still
# reproduces, the baseline must run the PRE-FIX summarizer (fidelity OFF) on the
# SAME code. Gated by an internal env var the harness sets per-subprocess; it is
# NOT a user-facing setting. Default (unset) == on.
_L1_IDENTIFIER_FIDELITY = (
    "IDENTIFIER FIDELITY (do not violate): Never merge, group, range-collapse, or\n"
    "abbreviate distinct identifier->value mappings (recovery codes, IDs, keys, file\n"
    "paths, owner/person names). Each distinct identifier and its FULL value must\n"
    "survive verbatim and separately, even when many look similar — similar is NOT\n"
    "repetition. Never write a grouped/range line like \"1300/1600/1900 = Name\"; emit\n"
    "one line per distinct identifier. Never truncate a value mid-word.\n"
)
_L2_IDENTIFIER_FIDELITY = (
    "IDENTIFIER FIDELITY (do not violate): Never merge, group, range-collapse, or\n"
    "truncate distinct identifier->value mappings (codes, IDs, keys, paths, names) —\n"
    "one line per distinct identifier with its FULL value; \"similar\" is NOT a reason\n"
    "to combine. No grouped/range lines like \"1300/1600/1900 = Name\".\n"
)


def _identifier_fidelity_enabled() -> bool:
    """Default ON. Only the AC-5 baseline-repro arm sets this to a falsey value
    to reproduce pre-fix (merge-prone) summarization on identical code."""
    val = os.environ.get("LCM_IDENTIFIER_FIDELITY")
    if val is None:
        return True
    return val.strip().lower() not in ("0", "false", "no", "off")


def _build_l1_prompt(text: str, token_budget: int, depth: int,
                     focus_topic: str = "", custom_instructions: str = "") -> str:
    """Level 1: preserve details."""
    depth_guidance = {
        0: "Preserve decisions, rationale, constraints, active tasks, file paths, commands, and specific values.",
        1: "Distill into arc-level outcomes: what evolved, what was decided, current state. Drop per-turn detail.",
        2: "Capture durable narrative: decisions in effect, completed milestones, timeline. Drop process detail.",
    }
    guidance = depth_guidance.get(depth, depth_guidance[2])

    focus_guidance = _build_l1_focus_brief(focus_topic)

    custom_block = ""
    if custom_instructions:
        custom_block = f"\nAdditional instructions:\n{custom_instructions}\n"

    fidelity = _L1_IDENTIFIER_FIDELITY if _identifier_fidelity_enabled() else ""

    return f"""Summarize this conversation segment for future turns.
{guidance}
Remove repetition and conversational filler.
{fidelity}End with: "Expand for details about: <what was compressed>"
{focus_guidance}{custom_block}

Target ~{token_budget} tokens.

CONTENT:
{text}"""


def _build_l2_prompt(text: str, token_budget: int,
                     focus_topic: str = "", custom_instructions: str = "") -> str:
    """Level 2: aggressive bullet points."""

    focus_guidance = _build_l2_focus_brief(focus_topic)

    custom_block = ""
    if custom_instructions:
        custom_block = f"\nAdditional instructions:\n{custom_instructions}\n"

    fidelity = _L2_IDENTIFIER_FIDELITY if _identifier_fidelity_enabled() else ""

    return f"""Compress this into bullet points. Maximum {token_budget} tokens.
Keep only: decisions made, files changed, errors hit, current state.
Drop all reasoning, alternatives considered, and process detail.
{fidelity}{focus_guidance}{custom_block}

CONTENT:
{text}"""


_L3_TRUNCATION_MARKER = (
    "\n\n[...deterministic truncation — details available via lcm_expand...]\n\n"
)


def _truncate_text_to_tokens(text: str, max_tokens: int, *, from_end: bool = False) -> str:
    """Truncate ``text`` to at most ``max_tokens`` tokens for L3 fallback."""
    if max_tokens <= 0 or not text:
        return ""
    enc = _token_module._get_encoder()
    if enc is not None:
        try:
            tokens = enc.encode(text)
            if len(tokens) <= max_tokens:
                return text
            kept = tokens[-max_tokens:] if from_end else tokens[:max_tokens]
            return enc.decode(kept)
        except Exception:
            pass
    if count_tokens(text) <= max_tokens:
        return text
    length = len(text)
    non_ascii = 0 if text.isascii() else sum(1 for ch in text if ord(ch) > 127)
    ratio = (non_ascii / length) if length else 0.0
    if ratio >= 0.5:
        divisor = 1.5
    elif ratio >= 0.2:
        divisor = 2.5
    else:
        divisor = _token_module._CHARS_PER_TOKEN
    char_budget = max(1, int(max_tokens * divisor))
    # The estimate is approximate; correct any overshoot in a few bounded steps
    # so the returned slice never exceeds the token budget.
    for _ in range(8):
        candidate = text[-char_budget:] if from_end else text[:char_budget]
        estimated = count_tokens(candidate)
        if estimated <= max_tokens or char_budget <= 1:
            return candidate
        char_budget = max(1, int(char_budget * max_tokens / estimated) - 1)
    return text[-char_budget:] if from_end else text[:char_budget]


def _deterministic_truncate(text: str, max_tokens: int) -> str:
    """Level 3: no LLM, just truncate deterministically.

    Keeps the first and last portions to preserve start context and most recent
    state. Guaranteed to converge. Budgeted in *tokens* via the tiktoken encoder
    (not a flat chars*4 estimate), so the result honours ``max_tokens`` even for
    CJK / dense scripts, where chars*4 overshoots ~2-4x and would defeat the very
    budget L3 exists to guarantee.
    """
    if count_tokens(text) <= max_tokens:
        return text

    marker_tokens = count_tokens(_L3_TRUNCATION_MARKER)
    if max_tokens <= marker_tokens + 4:
        # Budget too small to afford the head/tail marker; single head cut.
        return _truncate_text_to_tokens(text, max_tokens)

    def assemble(body_tokens: int) -> str:
        head_tokens = body_tokens // 2
        tail_tokens = body_tokens - head_tokens
        head = _truncate_text_to_tokens(text, head_tokens)
        tail = _truncate_text_to_tokens(text, tail_tokens, from_end=True)
        return head + _L3_TRUNCATION_MARKER + tail

    # ``count_tokens`` is exact with tiktoken, but the no-tiktoken fallback is
    # intentionally a script-density estimate and is not additive: counting the
    # CJK head, ASCII marker, and CJK tail separately can fit while the combined
    # string exceeds ``max_tokens``. Binary search the body budget against the
    # final assembled result so L3 is bounded under both counters.
    best = _L3_TRUNCATION_MARKER
    low = 0
    high = max_tokens - marker_tokens
    while low <= high:
        body_tokens = (low + high) // 2
        candidate = assemble(body_tokens)
        if count_tokens(candidate) <= max_tokens:
            best = candidate
            low = body_tokens + 1
        else:
            high = body_tokens - 1
    return best


def _redact_summary_input(text: str) -> str:
    """Strip secrets and request-signing values before the summarizer sees them.

    Ingest redaction (``sensitive_patterns``) is opt-in, so serialized chunks
    reach here raw. Dense signing material (billing-header ``cch=``,
    ``*signature`` values) trips model safeguards (``[cyber]``) and costs a
    failed attempt per chunk; credentials in summaries persist in lcm.db
    (t_c2107577). Values are masked, keys and narrative are kept. The L3
    truncation below uses the same redacted text.
    """
    if not text:
        return text
    try:
        from agent.redact import redact_signing_material, redact_sensitive_text
    except Exception:  # vendored plugin running outside the fork
        return text
    return redact_signing_material(
        redact_sensitive_text(text, force=True, redact_url_credentials=True)
    )


# t_cdf67f57 (Apollo 2026-09-30 18:20): when every summary route refused the
# segment, the node never carries refusal text and never looks like a real
# summary. It carries this explicit marker plus the deterministic excerpt, and
# the operator is paged once per session.
SUMMARY_UNAVAILABLE_MARKER = (
    "[summary_unavailable: every summary route refused this segment; "
    "deterministic excerpt follows, expand the node for the source]\n"
)
_PAGED_SUMMARY_UNAVAILABLE: set[str] = set()
_PAGED_SUMMARY_UNAVAILABLE_LOCK = threading.Lock()


def _send_summary_unavailable_page(message: str) -> None:
    """Best-effort #alerts page via the fleet notify.py; never raises."""
    try:
        import subprocess
        import sys
        from pathlib import Path

        try:
            from hermes_cli.config import get_hermes_home
            home = Path(str(get_hermes_home()))
        except Exception:
            home = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
        script = home / "scripts" / "notify.py"
        if not script.exists():
            logger.warning("LCM summary_unavailable page skipped: %s missing", script)
            return
        subprocess.Popen(
            [sys.executable, str(script), "--send", message,
             "--channel", "discord", "--sev", "error"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            # detached-spawn: ok — one-shot notify.py page, must outlive the turn or process that raised it
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except Exception:
        logger.warning("LCM summary_unavailable page failed", exc_info=True)


def _page_summary_unavailable_once(session_id: str, routes: list[str]) -> bool:
    """Page at most once per session; returns True when this call paged."""
    key = session_id or "<no-session>"
    with _PAGED_SUMMARY_UNAVAILABLE_LOCK:
        if key in _PAGED_SUMMARY_UNAVAILABLE:
            return False
        _PAGED_SUMMARY_UNAVAILABLE.add(key)
    _send_summary_unavailable_page(
        "LCM summary_unavailable: every summary route refused a segment "
        f"(session {key}, routes {', '.join(dict.fromkeys(routes))}); stored a "
        "marker + deterministic excerpt instead. Card t_cdf67f57."
    )
    return True


def summarize_with_escalation(
    text: str,
    source_tokens: int,
    token_budget: int,
    depth: int = 0,
    model: str = "",
    timeout: float | None = None,
    l2_budget_ratio: float = 0.50,
    l3_truncate_tokens: int = 512,
    focus_topic: str = "",
    custom_instructions: str = "",
    fallback_models: list[str] | tuple[str, ...] | None = None,
    circuit_breaker: SummaryCircuitBreaker | None = None,
    spend_guard: "SummarySpendGuard | None" = None,
    session_id: str = "",
) -> tuple[str, int]:
    """Run 3-level escalation. Returns (summary, level_used).

    Guarantees convergence: level 3 is deterministic and always produces
    output shorter than the source.
    """
    text = _redact_summary_input(text)
    # Both prompts interpolate these too; the auto focus topic is built from
    # recent user messages that ingest redaction (opt-in) leaves raw.
    focus_topic = _redact_summary_input(focus_topic)
    custom_instructions = _redact_summary_input(custom_instructions)
    segment_key = _segment_key(
        text, focus_topic=focus_topic, custom_instructions=custom_instructions
    )
    refused_routes: list[str] = []
    truncated_routes: list[str] = []
    # Level 1: detailed summary
    l1_prompt = _build_l1_prompt(text, token_budget, depth,
                                 focus_topic=focus_topic,
                                 custom_instructions=custom_instructions)
    l1_result = _invoke_summary_llm_chain(
        l1_prompt,
        token_budget * 2,
        model=model,
        fallback_models=fallback_models,
        timeout=timeout,
        circuit_breaker=circuit_breaker,
        spend_guard=spend_guard,
        accepts_result=lambda result: count_tokens(result) < source_tokens,
        segment_key=segment_key,
        refused_routes=refused_routes,
        truncated_routes=truncated_routes,
    )

    if l1_result:
        logger.debug("L1 summarization succeeded (%d tokens)", count_tokens(l1_result))
        return l1_result, 1

    # Level 2: aggressive bullets at reduced budget
    l2_budget = int(token_budget * l2_budget_ratio)
    l2_prompt = _build_l2_prompt(text, l2_budget,
                                 focus_topic=focus_topic,
                                 custom_instructions=custom_instructions)
    l2_result = _invoke_summary_llm_chain(
        l2_prompt,
        l2_budget * 2,
        model=model,
        fallback_models=fallback_models,
        timeout=timeout,
        circuit_breaker=circuit_breaker,
        spend_guard=spend_guard,
        accepts_result=lambda result: count_tokens(result) < source_tokens,
        segment_key=segment_key,
        refused_routes=refused_routes,
        truncated_routes=truncated_routes,
    )

    if l2_result:
        logger.debug("L2 summarization succeeded (%d tokens)", count_tokens(l2_result))
        return l2_result, 2

    # Level 3: deterministic truncation — guaranteed convergence
    l3_result = _deterministic_truncate(text, l3_truncate_tokens)
    if refused_routes and not truncated_routes:  # a route that was cut off did not refuse
        logger.warning(
            "LCM summary_unavailable session=%s: every route refused (%s); "
            "storing marker + deterministic excerpt",
            session_id or "<no-session>", ", ".join(dict.fromkeys(refused_routes)),
        )
        _page_summary_unavailable_once(session_id, refused_routes)
        l3_result = SUMMARY_UNAVAILABLE_MARKER + l3_result
    logger.debug("L3 deterministic truncation (%d tokens)", count_tokens(l3_result))
    return l3_result, 3
