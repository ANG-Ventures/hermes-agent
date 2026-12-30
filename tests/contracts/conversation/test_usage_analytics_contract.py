"""Contract suite for ``UsageAnalytics`` (persistence/conversation/usage.py): the dashboard usage reads and the insights reads.

Seeds go through public verbs (``sessions.create``, ``usage.queue_usage`` then ``flush_usage``, ``usage.record_auxiliary_usage``, ``messages.append``) and the session row-dict seam (``started_at``, one NULL ``tool_call_count`` cell). Where the read defines no total order the rows compare as a multiset.
"""

from __future__ import annotations

import time
from collections import Counter
from datetime import UTC, datetime
from typing import Any, Optional

import pytest

from persistence import SessionId
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta

C = 1_750_000_000.0  # the window bound every case reads at
FAR = C + 10 * 86400  # a bound after every seeded session

CLI_CALLS = r'[{"id": "k1", "type": "function", "function": {"name": "skill_view", "arguments": "{\"name\": \"alpha\"}"}}, {"id": "k2", "type": "function", "function": {"name": "terminal", "arguments": "{\"command\": \"ls\"}"}}]'
LOCAL_CALLS = r'[{"id": "l1", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\": \"a\"}"}}]'
TG_CALLS = r'[{"id": "t1", "type": "function", "function": {"name": "terminal", "arguments": "{\"command\": \"hermes skill_manage list\"}"}}]'


def _reads(store: Any, *names: str) -> list[Any]:
    return [getattr(store.usage_analytics, name) for name in names]


def _bag(rows: list[dict[str, Any]]) -> Counter:
    return Counter(tuple(sorted(row.items())) for row in rows)


def _session(backend: Any, scope: Any, store: Any, session_id: str, started_at: float, *, source: str = "cli", model: Optional[str] = None) -> None:
    store.sessions.create(NewSession(SessionId(session_id), source, model=model))
    backend.scope_store(scope)["sessions"][session_id]["started_at"] = datetime.fromtimestamp(started_at, UTC)


def _delta(store: Any, session_id: str, model: str, provider: str, *, base_url: Optional[str] = None, estimated: Optional[float] = None,
           actual: Optional[float] = None, cost_status: Optional[str] = None, cost_source: Optional[str] = None, **tokens: int) -> None:
    store.usage.queue_usage(SessionId(session_id), UsageDelta(
        tokens=TokenCounts(**tokens), api_call_count=1, estimated_cost_usd=estimated, actual_cost_usd=actual,
        cost_status=cost_status, cost_source=cost_source, route=BillingRoute(model, provider, base_url)))
    assert store.usage.flush_usage()


def _call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def _seed_sessions(backend: Any, scope: Any, store: Any) -> None:
    """Session rows on both sides of ``C`` over two local days: models ``m-a`` on two providers, ``m-b``, unset and ``''``."""
    _session(backend, scope, store, "s-before", C - 10)
    _delta(store, "s-before", "m-a", "p-1", input_tokens=100, output_tokens=10)
    _session(backend, scope, store, "s-equal", C)
    _delta(store, "s-equal", "m-a", "p-1", input_tokens=1, output_tokens=1)
    _session(backend, scope, store, "s-a1", C + 100)
    _delta(store, "s-a1", "m-a", "p-1", estimated=0.5, input_tokens=10, output_tokens=5, cache_read_tokens=2, reasoning_tokens=3)
    store.messages.append(SessionId("s-a1"), NewMessage("assistant", "", C + 101, tool_calls=(_call("c1", "terminal", "{}"), _call("c2", "read_file", "{}"))))
    _session(backend, scope, store, "s-a2", C + 200)
    _delta(store, "s-a2", "m-a", "p-2", estimated=0.25, input_tokens=20, output_tokens=10)
    backend.scope_store(scope)["sessions"]["s-a2"]["tool_call_count"] = None
    _session(backend, scope, store, "s-b", C + 86400)
    _delta(store, "s-b", "m-b", "p-1", actual=0.4, cost_status="final", cost_source="api", input_tokens=7, output_tokens=3)
    _session(backend, scope, store, "s-none", C + 300)
    _session(backend, scope, store, "s-empty", C + 400, model="")


def _seed_calls(backend: Any, scope: Any, store: Any) -> None:
    """Main-loop and auxiliary attribution rows on sessions at and after ``C``."""
    _session(backend, scope, store, "u-old", C)
    _delta(store, "u-old", "m-a", "p-1", input_tokens=1000, output_tokens=1)
    store.usage.record_auxiliary_usage(SessionId("u-old"), "vision", model="m-v", billing_provider="p-v", tokens=TokenCounts(input_tokens=500))
    _session(backend, scope, store, "u-1", C + 10)
    _delta(store, "u-1", "m-a", "p-1", base_url="https://a", estimated=0.5, input_tokens=10, output_tokens=5, cache_read_tokens=1, reasoning_tokens=2)
    _delta(store, "u-1", "m-a", "p-1", base_url="https://b", estimated=0.25, input_tokens=4, output_tokens=2)
    _session(backend, scope, store, "u-2", C + 20)
    _delta(store, "u-2", "m-a", "p-1", input_tokens=30, output_tokens=10)
    _session(backend, scope, store, "u-3", C + 30)
    _delta(store, "u-3", "m-a", "p-2", input_tokens=1, output_tokens=1)
    store.usage.record_auxiliary_usage(SessionId("u-1"), "vision", model="m-v", billing_provider="p-v", tokens=TokenCounts(input_tokens=50, output_tokens=5), estimated_cost_usd=0.1)
    store.usage.record_auxiliary_usage(SessionId("u-2"), "vision", model="m-v", billing_provider="p-v", tokens=TokenCounts(input_tokens=20, output_tokens=2, cache_read_tokens=4, reasoning_tokens=1))
    store.usage.record_auxiliary_usage(SessionId("u-1"), "compression", model="m-a", billing_provider="p-1", tokens=TokenCounts(input_tokens=3, output_tokens=1))
    store.usage.record_auxiliary_usage(SessionId("u-3"), "title_generation")


def _seed_messages(backend: Any, scope: Any, store: Any) -> None:
    """Transcripts of a ``cli``, a ``local`` (created by ``cli``), a ``telegram`` and an older session."""
    def append(session_id: str, role: str, content: str, at: float, **fields: Any) -> None:
        store.messages.append(SessionId(session_id), NewMessage(role, content, at, **fields))

    _session(backend, scope, store, "m-old", C - 1)
    append("m-old", "assistant", "", C - 1, tool_calls=(_call("o1", "skill_view", '{"name": "old"}'),))
    _session(backend, scope, store, "m-cli", C)
    append("m-cli", "user", "hi", C + 1)
    append("m-cli", "assistant", "", C + 2, tool_calls=(_call("k1", "skill_view", '{"name": "alpha"}'), _call("k2", "terminal", '{"command": "ls"}')))
    append("m-cli", "tool", "ok", C + 3, tool_name="terminal", tool_call_id="k2")
    append("m-cli", "tool", "ok", C + 4, tool_call_id="k1")
    append("m-cli", "assistant", "done", C + 5)
    store.sessions.create(NewSession(SessionId("m-local"), "local"))
    store.sessions.create(NewSession(SessionId("m-local"), "cli"))
    backend.scope_store(scope)["sessions"]["m-local"]["started_at"] = datetime.fromtimestamp(C + 5, UTC)
    append("m-local", "user", "q", C + 6)
    append("m-local", "assistant", "", C + 7, tool_calls=(_call("l1", "read_file", '{"path": "a"}'),))
    append("m-local", "tool", "x", C + 8, tool_name="read_file", tool_call_id="l1")
    _session(backend, scope, store, "m-tg", C + 10, source="telegram")
    append("m-tg", "assistant", "", C + 11, tool_calls=(_call("t1", "terminal", '{"command": "hermes skill_manage list"}'),))
    append("m-tg", "tool", "x", C + 12, tool_name="terminal", tool_call_id="t1")


# ── dashboard read ───────────────────────────────────────────────────────────


def _by_id(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    assert len({row["session_id"] for row in rows}) == len(rows)
    return {row["session_id"]: row for row in rows}


def test_usage_ledger_reads_every_window_session_with_its_counters(backend, scope_a):
    store = backend.open(scope_a)
    (ledger,) = _reads(store, "usage_ledger")
    _seed_sessions(backend, scope_a, store)
    rows = _by_id(ledger(started_after=C))
    # CONTRACT: sessions started strictly after the bound, one row each, sessions without usage or model included.
    assert set(rows) == {"s-a1", "s-a2", "s-b", "s-none", "s-empty"}
    a1 = rows["s-a1"]
    usage = a1.pop("usage")
    # CONTRACT: the stored counters and the local calendar day of started_at.
    assert a1 == {
        "session_id": "s-a1", "day": time.strftime("%Y-%m-%d", time.localtime(C + 100)), "started_at": C + 100, "model": "m-a",
        "billing_provider": "p-1", "tool_call_count": 2, "api_call_count": 1, "input_tokens": 10, "output_tokens": 5,
        "cache_read_tokens": 2, "reasoning_tokens": 3, "estimated_cost_usd": 0.5, "actual_cost_usd": None}
    assert [(row["model"], row["task"], row["input_tokens"]) for row in usage] == [("m-a", "", 10)]
    # CONTRACT: cells read as stored (a NULL tool-call count, an unset or empty model); a session without calls has no usage rows.
    assert (rows["s-a2"]["tool_call_count"], rows["s-none"]["model"], rows["s-empty"]["model"]) == (None, None, "")
    assert rows["s-none"]["usage"] == rows["s-empty"]["usage"] == []
    # CONTRACT: an empty window reads no rows.
    assert ledger(started_after=FAR) == []


def test_usage_ledger_lists_main_loop_and_task_rows(backend, scope_a):
    store = backend.open(scope_a)
    (ledger,) = _reads(store, "usage_ledger")
    before = time.time()
    _seed_calls(backend, scope_a, store)
    after = time.time()
    rows = _by_id(ledger(started_after=C))
    assert set(rows) == {"u-1", "u-2", "u-3"}
    for row in rows.values():
        # CONTRACT: last_seen is the latest write of the usage row.
        assert all(before <= usage.pop("last_seen") <= after for usage in row["usage"])

    def usage(model, provider, task, input_tokens, output_tokens, cache_read=0, reasoning=0, estimated=0.0):
        return {"model": model, "billing_provider": provider, "billing_name": None, "task": task, "api_call_count": 1, "input_tokens": input_tokens,
                "output_tokens": output_tokens, "cache_read_tokens": cache_read, "reasoning_tokens": reasoning,
                "estimated_cost_usd": estimated, "actual_cost_usd": 0.0}

    # CONTRACT: every per-call row of the session, main loop ('') and tasks alike, one per stored route.
    assert _bag(rows["u-1"]["usage"]) == _bag([
        usage("m-a", "p-1", "", 10, 5, 1, 2, 0.5), usage("m-a", "p-1", "", 4, 2, estimated=0.25),
        usage("m-v", "p-v", "vision", 50, 5, estimated=0.1), usage("m-a", "p-1", "compression", 3, 1)])
    # CONTRACT: an auxiliary call without a route reads model 'unknown' and provider ''.
    assert _bag(rows["u-3"]["usage"]) == _bag([usage("m-a", "p-2", "", 1, 1), usage("unknown", "", "title_generation", 0, 0)])
    # CONTRACT: auxiliary rows are not in the session counters.
    assert rows["u-1"]["input_tokens"] == 14


# ── insights reads over per-call usage rows ───────────────────────────────────


def test_per_call_rows_carry_actual_cost_and_cost_labels(backend, scope_a):
    store = backend.open(scope_a)
    ledger, model_usage = _reads(store, "usage_ledger", "insight_model_usage")
    _session(backend, scope_a, store, "c-1", C + 5)
    _delta(store, "c-1", "m-a", "p-1", actual=0.4, cost_status="final", cost_source="api", input_tokens=1, output_tokens=1)
    _delta(store, "c-1", "m-a", "p-1", actual=0.1, input_tokens=1, output_tokens=1)
    # CONTRACT: a usage row sums its actual cost; an unlabelled call keeps the stored cost status and source.
    (session,) = ledger(started_after=C)
    assert [row["actual_cost_usd"] for row in session["usage"]] == [pytest.approx(0.5)]
    (usage,) = model_usage(started_since=C)
    assert (usage["actual_cost_usd"], usage["cost_status"], usage["cost_source"]) == (pytest.approx(0.5), "final", "api")


def _usage_row(session_id: str, model: str, provider: str, input_tokens: int, output_tokens: int, *, base_url: str = "",
               cache_read: int = 0, reasoning: int = 0, estimated: float = 0.0) -> dict[str, Any]:
    return {"session_id": session_id, "model": model, "billing_provider": provider, "billing_name": None, "billing_base_url": base_url, "billing_mode": "",
            "api_call_count": 1, "input_tokens": input_tokens, "output_tokens": output_tokens, "cache_read_tokens": cache_read,
            "cache_write_tokens": 0, "reasoning_tokens": reasoning, "estimated_cost_usd": estimated, "actual_cost_usd": 0.0,
            "cost_status": None, "cost_source": None}


def test_insight_model_usage_reads_every_row_at_or_after_the_bound(backend, scope_a):
    store = backend.open(scope_a)
    (model_usage,) = _reads(store, "insight_model_usage")
    _seed_calls(backend, scope_a, store)
    later = [
        _usage_row("u-1", "m-a", "p-1", 10, 5, base_url="https://a", cache_read=1, reasoning=2, estimated=0.5),
        _usage_row("u-1", "m-a", "p-1", 4, 2, base_url="https://b", estimated=0.25),
        _usage_row("u-1", "m-v", "p-v", 50, 5, estimated=0.1),
        _usage_row("u-1", "m-a", "p-1", 3, 1),
        _usage_row("u-2", "m-a", "p-1", 30, 10),
        _usage_row("u-2", "m-v", "p-v", 20, 2, cache_read=4, reasoning=1),
        _usage_row("u-3", "m-a", "p-2", 1, 1),
        _usage_row("u-3", "unknown", "", 0, 0),
    ]
    # CONTRACT: every usage row, main loop and auxiliary alike, of sessions started at or after the bound (inclusive),
    # unordered, with unset route fields as ''.
    assert _bag(model_usage(started_since=C)) == _bag([*later, _usage_row("u-old", "m-a", "p-1", 1000, 1), _usage_row("u-old", "m-v", "p-v", 500, 0)])
    assert _bag(model_usage(started_since=C + 10)) == _bag(later)
    # CONTRACT: an empty window reads no rows.
    assert model_usage(started_since=FAR) == []


def test_a_billing_name_labels_the_usage_row_and_is_no_route(backend, scope_a):
    store = backend.open(scope_a)
    ledger, model_usage = _reads(store, "usage_ledger", "insight_model_usage")
    _session(backend, scope_a, store, "n-1", C + 5)
    route = BillingRoute("m-a", "custom", "http://box/v1")
    for name in (None, "my-box", None):
        store.usage.queue_usage(SessionId("n-1"), UsageDelta(tokens=TokenCounts(input_tokens=10), api_call_count=1, route=route, billing_name=name))
    assert store.usage.flush_usage()
    # CONTRACT: the name is outside the row's key (calls before and after it share the row) and a call without one keeps it.
    (session,) = ledger(started_after=C)
    for (row,) in (session["usage"], model_usage(started_since=C)):
        assert (row["billing_provider"], row["billing_name"], row["api_call_count"]) == ("custom", "my-box", 3)
    # CONTRACT: what a resume reads is the dispatch route, never the name.
    assert store.usage.recent_route(SessionId("n-1")).route == route
    assert store.sessions.get(SessionId("n-1")).billing_provider == "custom"


# ── insights reads over sessions and messages ─────────────────────────────────


def _insight_session(session_id: str, started_at: float, **cells: Any) -> dict[str, Any]:
    return {"id": session_id, "source": "cli", "model": None, "started_at": started_at, "ended_at": None, "message_count": 0, "tool_call_count": 0,
            "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "billing_provider": None,
            "billing_base_url": None, "billing_mode": None, "estimated_cost_usd": None, "actual_cost_usd": None, "cost_status": None,
            "cost_source": None, "api_call_count": 0, **cells}


def test_insight_sessions_newest_first_from_the_bound(backend, scope_a):
    store = backend.open(scope_a)
    (sessions,) = _reads(store, "insight_sessions")
    _seed_sessions(backend, scope_a, store)
    # CONTRACT: sessions started at or after the bound (inclusive), newest first (distinct starts here), with the stored
    # cells: a NULL tool-call cell reads None and an unaccounted session keeps unset costs.
    assert sessions(started_since=C) == [
        _insight_session("s-b", C + 86400, model="m-b", input_tokens=7, output_tokens=3, billing_provider="p-1", estimated_cost_usd=0.0,
                         actual_cost_usd=0.4, cost_status="final", cost_source="api", api_call_count=1),
        _insight_session("s-empty", C + 400, model=""),
        _insight_session("s-none", C + 300),
        _insight_session("s-a2", C + 200, model="m-a", tool_call_count=None, input_tokens=20, output_tokens=10, billing_provider="p-2",
                         estimated_cost_usd=0.25, api_call_count=1),
        _insight_session("s-a1", C + 100, model="m-a", message_count=1, tool_call_count=2, input_tokens=10, output_tokens=5,
                         cache_read_tokens=2, billing_provider="p-1", estimated_cost_usd=0.5, api_call_count=1),
        _insight_session("s-equal", C, model="m-a", input_tokens=1, output_tokens=1, billing_provider="p-1", estimated_cost_usd=0.0,
                         api_call_count=1),
    ]
    # CONTRACT: an empty window reads no rows.
    assert sessions(started_since=FAR) == []


def test_insight_source_filter_includes_local_rows_created_by_the_surface(backend, scope_a):
    store = backend.open(scope_a)
    (sessions,) = _reads(store, "insight_sessions")
    _seed_messages(backend, scope_a, store)
    ids = lambda source: [row["id"] for row in sessions(started_since=C, source=source)]
    # CONTRACT: no source (or '') reads every window session, newest first.
    assert ids(None) == ids("") == ["m-tg", "m-local", "m-cli"]
    # CONTRACT: a source reads its own sessions plus the 'local' sessions that surface created.
    assert ids("cli") == ["m-local", "m-cli"]
    # CONTRACT: 'local' matches the stored source itself.
    assert ids("local") == ["m-local"]
    assert ids("telegram") == ["m-tg"]
    assert ids("nope") == []
    local = sessions(started_since=C, source="cli")[0]
    # CONTRACT: the row keeps its stored source and counts every transcript row and tool call.
    assert (local["source"], local["message_count"], local["tool_call_count"]) == ("local", 3, 1)


def test_insight_tool_result_counts_need_a_tool_name(backend, scope_a):
    store = backend.open(scope_a)
    (counts,) = _reads(store, "insight_tool_result_counts")
    _seed_messages(backend, scope_a, store)
    # CONTRACT: tool rows with a tool_name, counted per (session, tool), unordered; a tool row without a name and the
    # session started before the bound are excluded.
    assert _bag(counts(started_since=C)) == _bag([
        {"session_id": "m-cli", "tool_name": "terminal", "count": 1},
        {"session_id": "m-local", "tool_name": "read_file", "count": 1},
        {"session_id": "m-tg", "tool_name": "terminal", "count": 1},
    ])
    # CONTRACT: the source filter applies, local surface arm included.
    assert _bag(counts(started_since=C, source="cli")) == _bag([
        {"session_id": "m-cli", "tool_name": "terminal", "count": 1},
        {"session_id": "m-local", "tool_name": "read_file", "count": 1},
    ])
    # CONTRACT: the bound is inclusive on the session's start: a later bound drops the session started at C.
    assert _bag(counts(started_since=C + 1)) == _bag([
        {"session_id": "m-local", "tool_name": "read_file", "count": 1},
        {"session_id": "m-tg", "tool_name": "terminal", "count": 1},
    ])
    assert counts(started_since=C, source="nope") == []


def test_insight_tool_call_payloads_are_the_stored_text(backend, scope_a):
    store = backend.open(scope_a)
    (payloads,) = _reads(store, "insight_tool_call_payloads")
    _seed_messages(backend, scope_a, store)
    # CONTRACT: every assistant row with tool calls, unordered, as its stored JSON text; rows without calls are excluded.
    assert _bag(payloads(started_since=C)) == _bag([
        {"session_id": "m-cli", "tool_calls": CLI_CALLS},
        {"session_id": "m-local", "tool_calls": LOCAL_CALLS},
        {"session_id": "m-tg", "tool_calls": TG_CALLS},
    ])
    assert payloads(started_since=C, source="telegram") == [{"session_id": "m-tg", "tool_calls": TG_CALLS}]
    assert payloads(started_since=FAR) == []


def test_insight_skill_call_payloads_match_the_text_anywhere(backend, scope_a):
    store = backend.open(scope_a)
    (skills,) = _reads(store, "insight_skill_call_payloads")
    _seed_messages(backend, scope_a, store)
    # CONTRACT: assistant rows whose tool_calls text contains skill_view or skill_manage anywhere (a name inside a terminal
    # call's arguments included), with the row timestamp, unordered.
    assert _bag(skills(started_since=C)) == _bag([
        {"tool_calls": CLI_CALLS, "timestamp": C + 2},
        {"tool_calls": TG_CALLS, "timestamp": C + 11},
    ])
    assert skills(started_since=C, source="cli") == [{"tool_calls": CLI_CALLS, "timestamp": C + 2}]
    assert skills(started_since=C, source="local") == []


def test_insight_message_stats_over_rows_and_over_none(backend, scope_a):
    store = backend.open(scope_a)
    (stats,) = _reads(store, "insight_message_stats")
    _seed_messages(backend, scope_a, store)
    # CONTRACT: one row counting every message of the window's sessions and its user, assistant and tool rows.
    assert stats(started_since=C) == {"total_messages": 10, "user_messages": 2, "assistant_messages": 4, "tool_messages": 4}
    assert stats(started_since=C, source="cli") == {"total_messages": 8, "user_messages": 2, "assistant_messages": 3, "tool_messages": 3}
    assert stats(started_since=C, source="telegram") == {"total_messages": 2, "user_messages": 0, "assistant_messages": 1, "tool_messages": 1}
    none = {"total_messages": 0, "user_messages": None, "assistant_messages": None, "tool_messages": None}
    # CONTRACT: over no rows the count is 0 and the per-role sums None.
    assert stats(started_since=C, source="nope") == none
    assert stats(started_since=FAR) == none
