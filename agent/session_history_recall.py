"""Session-history leg of turn-start recall (t_0bfb2615; design note on the card).

Runs the ``lcm_grep`` full-text search over every earlier session of the agent's own LCM store on the CURRENT
user message and adds the hits after the memory-provider text, inside the same ``<memory-context>`` fence.

- Search: ``agent.context_compressor.search_history`` (LCMEngine), a pass-through to the function the
  ``lcm_grep`` tool runs, with ``match="any"`` (any-term, relevance-ranked); this module builds no FTS expression
  and does no term choice, ranking or cropping.
- Masking: ``redact_sensitive_text`` then ``mask_cards_for_tool("lcm_grep", ...)``, the tool-result masker.
- Store: the agent's bound engine; no path or environment is read here.
- Budget: ``max_hits`` / ``max_chars`` / ``timeout_s``; any failure injects nothing and counts the outcome.
- Switch: ``memory.session_history_recall.enabled`` (default false); off starts nothing.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_DEFAULT_MAX_HITS = 4
_DEFAULT_MAX_CHARS = 2000
_DEFAULT_TIMEOUT_S = 1.5
_HEADER = "## Session History (earlier sessions, lcm_grep snippets; expand with lcm_expand)"


def _config(agent: Any) -> Optional[Dict[str, Any]]:
    cfg = getattr(agent, "_session_history_recall_cfg", None)
    if not isinstance(cfg, dict) or cfg.get("enabled") is not True:
        return None
    return cfg


def _count(agent: Any, outcome: str) -> None:
    counts = getattr(agent, "_session_history_recall_counts", None)
    if not isinstance(counts, dict):
        counts = {}
        try:
            agent._session_history_recall_counts = counts
        except Exception:
            return
    counts[outcome] = counts.get(outcome, 0) + 1


def search_text(text: str) -> str:
    """The message with the gateway timestamp prefix dropped, whitespace collapsed. Term choice (stop words,
    rarest terms) is lcm_grep ``match="any"``'s own."""
    try:
        from gateway.message_timestamps import strip_leading_message_timestamps

        text = strip_leading_message_timestamps(text)[0]
    except Exception:
        pass
    return " ".join((text or "").split())


def _render(hits: list, *, max_hits: int, max_chars: int) -> str:
    lines = [_HEADER]
    used = len(_HEADER)
    for hit in hits[:max_hits]:
        try:
            when = datetime.fromtimestamp(float(hit.get("timestamp") or 0), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        except (TypeError, ValueError, OverflowError, OSError):
            when = "unknown time"
        if hit.get("window"):  # lcm_grep's wider hit text (window_chars > 0): the session around the hit
            line = f"- [{when}] (lcm_expand(store_id={hit.get('store_id')}))\n{hit['window']}"
        else:
            snippet = " ".join(str(hit.get("snippet") or "").split())
            line = f"- [{when}] {hit.get('role') or '?'}: {snippet} (lcm_expand(store_id={hit.get('store_id')}))"
        if used + 1 + len(line) > max_chars:
            break
        lines.append(line)
        used += 1 + len(line)
    return "\n".join(lines) if len(lines) > 1 else ""


def _search_block(agent: Any, query: str, cfg: Dict[str, Any], deadline: float) -> tuple[str, str]:
    """(outcome, block). Never raises."""
    engine = getattr(agent, "context_compressor", None)
    search = getattr(engine, "search_history", None)
    if not callable(search):
        return "no_engine", ""
    words = search_text(query)
    if not words:
        return "empty", ""
    max_hits = max(1, int(cfg.get("max_hits", _DEFAULT_MAX_HITS)))
    max_chars = max(200, int(cfg.get("max_chars", _DEFAULT_MAX_CHARS)))
    session_id = str(getattr(agent, "session_id", "") or "")
    window_chars = max(0, int(cfg.get("window_chars", 0) or 0))
    try:
        # The store drops this session's rows before LIMIT, so they cannot take the budget.
        kwargs: Dict[str, Any] = {"exclude_session_id": session_id}
        if window_chars:
            kwargs["window_chars"] = window_chars
        payload = search(words, limit=max_hits, timeout_s=max(0.0, deadline - time.monotonic()), **kwargs)
    except Exception as exc:
        logger.debug("session history recall search failed: %s", exc)
        return "error", ""
    if not isinstance(payload, dict):
        return "error", ""
    if payload.get("timeout"):
        return "timeout", ""
    if payload.get("error"):
        return "error", ""
    hits = [
        r for r in payload.get("results") or []
        if isinstance(r, dict) and r.get("type") == "message" and not r.get("from_current_session")
        and str(r.get("session_id") or "") != session_id
    ]
    block = _render(hits, max_hits=max_hits, max_chars=max_chars)
    if not block:
        return "empty", ""
    try:
        from agent.redact import redact_sensitive_text
        from agent.tool_dispatch_helpers import mask_cards_for_tool

        # The tool-result masker (cards) is the last pass, so every byte of the block went through it.
        # It masks card numbers only, so the secret redactor runs first: this text reaches the model
        # without the model asking for it.
        block = redact_sensitive_text(block, force=True, redact_url_credentials=True)
        block = mask_cards_for_tool("lcm_grep", block)
    except Exception:
        return "mask_error", ""
    if not isinstance(block, str):
        return "mask_error", ""
    return "injected", block


class _Leg:
    def __init__(self, agent: Any, query: str, cfg: Dict[str, Any]):
        self.agent = agent
        self.started = time.monotonic()
        self.deadline = self.started + max(0.0, float(cfg.get("timeout_s", _DEFAULT_TIMEOUT_S)))
        self.result: Optional[tuple[str, str]] = None

        def run() -> None:
            self.result = _search_block(agent, query, cfg, self.deadline)

        from agent.memory_provider import spawn_context_thread

        self.thread = spawn_context_thread(run, name="session-history-recall")
        self.thread.start()

    def finish(self) -> str:
        self.thread.join(max(0.0, self.deadline - time.monotonic()))
        outcome, block = self.result if self.result is not None else ("timeout", "")
        _count(self.agent, outcome)
        logger.info(
            "session_history_recall outcome=%s chars=%d ms=%d",
            outcome, len(block), int((time.monotonic() - self.started) * 1000),
        )
        return block


def begin(agent: Any, query: str) -> Optional[_Leg]:
    """Start the leg for this turn's ``query``; ``None`` (nothing started) when the switch is off."""
    cfg = _config(agent)
    if cfg is None or not query:
        return None
    try:
        return _Leg(agent, query, cfg)
    except Exception as exc:
        logger.debug("session history recall could not start: %s", exc)
        _count(agent, "error")
        return None


def join(provider_text: str, leg: Optional[_Leg]) -> str:
    """The provider text with the history block after it; exactly ``provider_text`` when there is no block."""
    if leg is None:
        return provider_text
    try:
        block = leg.finish()
    except Exception:
        block = ""
    if not block:
        return provider_text
    return f"{provider_text}\n\n{block}" if provider_text else block
