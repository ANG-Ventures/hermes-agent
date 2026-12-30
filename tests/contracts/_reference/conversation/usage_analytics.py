"""In-memory reference ``UsageAnalytics`` (test fixture).

The reads aggregate the other references' tables the way the store's SQL aggregates its own: session rows through the sessions reference's ``_record`` (which composes the usage reference's counters and the transcript counters), transcript rows of every visibility from the messages reference, and the usage reference's attribution rows (``routes``, ``route_usage``, ``route_costs`` and ``route_last_write``). A ``message_count`` or ``tool_call_count`` cell written on a session row directly (the row-dict seam: a damaged or legacy cell, NULL included) reads as stored.
"""

from __future__ import annotations

import json
import time
from typing import Any, Iterable, Iterator, Optional

from persistence.conversation.usage import TokenCounts

from ..backend import InMemoryBackend, register_repository
from .transcript_store import _StoredRow, transcripts_of

_Row = dict[str, Any]

_SESSION_COLUMNS = (
    "id", "source", "model", "started_at", "ended_at", "message_count", "tool_call_count", "input_tokens", "output_tokens",
    "cache_read_tokens", "cache_write_tokens", "billing_provider", "billing_base_url", "billing_mode", "estimated_cost_usd",
    "actual_cost_usd", "cost_status", "cost_source", "api_call_count",
)
# The transcript counters a cell written on the session row overrides.
_ROW_COUNTERS = ("message_count", "tool_call_count")
_LEDGER_COUNTERS = ("api_call_count", "input_tokens", "output_tokens", "cache_read_tokens", "reasoning_tokens", "estimated_cost_usd", "actual_cost_usd")
_TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")


def _sum(values: Iterable[Any]) -> Any:
    """``SUM``: ``None`` when no value is set."""
    present = [value for value in values if value is not None]
    return sum(present) if present else None


class InMemoryUsageAnalytics:
    """Reference implementation of the ``UsageAnalytics`` protocol."""

    def __init__(self, backend: InMemoryBackend) -> None:
        self._backend = backend

    # ── stored rows ───────────────────────────────────────────────────────────

    def _sessions(self) -> list[_Row]:
        """Every session row with the columns the reads use, as stored."""
        scope = self._backend.scope
        rows: list[_Row] = []
        for stored in self._backend.scope_store(scope).get("sessions", {}).values():
            record = self._backend.sessions._record(scope, stored, resolve_tool_pin=False)
            row = {name: getattr(record, name) for name in _SESSION_COLUMNS[1:]}
            row.update(id=str(record.session_id), created_source=record.created_source, reasoning_tokens=record.reasoning_tokens)
            row.update({name: stored[name] for name in _ROW_COUNTERS if name in stored})
            rows.append(row)
        return rows

    def _started_after(self, started_after: float) -> list[_Row]:
        return [row for row in self._sessions() if row["started_at"] > started_after]

    def _started_since(self, started_since: float, source: Optional[str]) -> list[_Row]:
        """The insights window: started at or after ``started_since``; with a source, that source or a ``local`` row created by it."""
        return [
            row for row in self._sessions()
            if row["started_at"] >= started_since
            and (not source or row["source"] == source or (row["source"] == "local" and row["created_source"] == source))
        ]

    def _messages(self, sessions: list[_Row]) -> Iterator[tuple[str, _StoredRow]]:
        """Every stored transcript row of ``sessions``, any visibility."""
        transcripts = transcripts_of(self._backend, self._backend.scope)
        for session in sessions:
            transcript = transcripts.get(session["id"])
            for stored in transcript.rows if transcript is not None else ():
                yield session["id"], stored

    def _calls(self, sessions: list[_Row]) -> list[_Row]:
        """The attribution rows of ``sessions`` as per-call usage rows (unset route fields ``''``, ``last_seen`` the latest write)."""
        tables = self._backend.scope_store(self._backend.scope).get("usage", {})
        ids = {session["id"] for session in sessions}
        rows: list[_Row] = []
        for (session_id, key), route in tables.get("routes", {}).items():
            if session_id not in ids:
                continue
            task, model, provider, base_url, mode = key
            tokens, estimated = tables["route_usage"].get((session_id, key), (TokenCounts(), 0.0))
            rows.append({
                "session_id": session_id, "model": model, "billing_provider": provider or "", "billing_base_url": base_url or "",
                "billing_mode": mode or "", "task": task or "", "api_call_count": route.api_call_count,
                **{name: getattr(tokens, name) for name in _TOKENS},
                "estimated_cost_usd": estimated,
                **dict(zip(("actual_cost_usd", "cost_status", "cost_source"), tables.get("route_costs", {}).get((session_id, key), (0.0, None, None)))),
                "billing_name": tables.get("route_names", {}).get((session_id, key)),
                "last_seen": tables["route_last_write"].get((session_id, key)),
            })
        return rows

    # ── dashboard read ────────────────────────────────────────────────────────

    def usage_ledger(self, *, started_after: float) -> list[dict[str, Any]]:
        sessions = self._started_after(started_after)
        calls: dict[str, list[_Row]] = {}
        for row in self._calls(sessions):
            calls.setdefault(row["session_id"], []).append({name: row[name] for name in ("model", "billing_provider", "billing_name", "task", *_LEDGER_COUNTERS, "last_seen")})
        return [
            {
                "session_id": row["id"],
                "day": time.strftime("%Y-%m-%d", time.localtime(row["started_at"])),
                **{name: row[name] for name in ("started_at", "model", "billing_provider", "tool_call_count", *_LEDGER_COUNTERS)},
                "usage": calls.get(row["id"], []),
            }
            for row in sessions
        ]

    # ── insights reads ────────────────────────────────────────────────────────

    def insight_sessions(self, *, started_since: float, source: Optional[str] = None) -> list[dict[str, Any]]:
        rows = sorted(self._started_since(started_since, source), key=lambda row: row["started_at"], reverse=True)
        return [{name: row[name] for name in _SESSION_COLUMNS} for row in rows]

    def insight_tool_result_counts(self, *, started_since: float, source: Optional[str] = None) -> list[dict[str, Any]]:
        counts: dict[tuple[str, str], int] = {}
        for session_id, stored in self._messages(self._started_since(started_since, source)):
            if stored.message.role == "tool" and stored.message.tool_name is not None:
                key = (session_id, stored.message.tool_name)
                counts[key] = counts.get(key, 0) + 1
        return [{"session_id": session_id, "tool_name": tool_name, "count": count} for (session_id, tool_name), count in counts.items()]

    def _tool_call_rows(self, started_since: float, source: Optional[str]) -> Iterator[tuple[str, _StoredRow, str]]:
        """Assistant rows with tool calls and their stored ``tool_calls`` text (the JSON array as the store encodes it)."""
        for session_id, stored in self._messages(self._started_since(started_since, source)):
            if stored.message.role == "assistant" and stored.message.tool_calls:
                yield session_id, stored, json.dumps(list(stored.message.tool_calls))

    def insight_tool_call_payloads(self, *, started_since: float, source: Optional[str] = None) -> list[dict[str, Any]]:
        return [{"session_id": session_id, "tool_calls": text} for session_id, _, text in self._tool_call_rows(started_since, source)]

    def insight_skill_call_payloads(self, *, started_since: float, source: Optional[str] = None) -> list[dict[str, Any]]:
        return [
            {"tool_calls": text, "timestamp": stored.epoch}
            for _, stored, text in self._tool_call_rows(started_since, source)
            if "skill_view" in text or "skill_manage" in text
        ]

    def insight_message_stats(self, *, started_since: float, source: Optional[str] = None) -> dict[str, Any]:
        roles = [stored.message.role for _, stored in self._messages(self._started_since(started_since, source))]
        return {
            "total_messages": len(roles),
            "user_messages": _sum(int(role == "user") for role in roles),
            "assistant_messages": _sum(int(role == "assistant") for role in roles),
            "tool_messages": _sum(int(role == "tool") for role in roles),
        }

    def insight_model_usage(self, *, started_since: float, source: Optional[str] = None) -> list[dict[str, Any]]:
        columns = (
            "session_id", "model", "billing_provider", "billing_base_url", "api_call_count", *_TOKENS,
            "estimated_cost_usd", "actual_cost_usd", "cost_status", "cost_source", "billing_mode", "billing_name",
        )
        return [{name: row[name] for name in columns} for row in self._calls(self._started_since(started_since, source))]


register_repository("usage_analytics", InMemoryUsageAnalytics)
