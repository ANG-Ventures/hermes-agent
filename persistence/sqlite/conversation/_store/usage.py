"""Usage accounting: the counters transaction the accounting queue applies, auxiliary usage, billing route and totals."""


from __future__ import annotations
import sqlite3
import time
from collections.abc import Callable
from typing import Any, Optional
from persistence.sqlite._holder import StoreHolder, T
from persistence.sqlite._session_router import home_of
from persistence.sqlite._last_active import (
    in_session_file,
    _expected_effective_last_active, _recompute_effective_last_active_for_session, _resolve_effective_last_active_root,
)
from persistence.sqlite.conversation._store.compression import _UNSET_CREATED_SOURCES
from persistence.sqlite.conversation._store.sessions import _insert_session_row, _is_explicit_branch_session, _own_profile_name, _session_lineage_root_to_tip


_TOKEN_COUNTERS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")
# UNKNOWN != 0 discriminators (agent/usage_pricing.USAGE_UNKNOWN_FIELDS): absorbing per session
# (``MAX(flag, ?)`` latches), so one unmeasured call marks the bucket for the session's life.
_USAGE_UNKNOWN_FLAGS = (
    "input_tokens_unknown", "output_tokens_unknown", "cache_read_tokens_unknown",
    "cache_write_tokens_unknown", "usage_unknown")
# Last-turn snapshot columns: NOT summed, COALESCE(?, existing) — last non-None wins — so a
# caller that does not pass them leaves the previous turn's split standing.
_LAST_TURN_FLAGS = tuple(f"last_turn_{f}" for f in _USAGE_UNKNOWN_FLAGS)
_LAST_TURN_COUNTERS = tuple(f"last_turn_{c}" for c in _TOKEN_COUNTERS)

def _token_update_sql(delta: bool) -> str:
    """``UPDATE sessions`` for one usage report: *delta* adds to the stored counters (CLI
    per-call path), otherwise sets them (gateway cumulative path). Cost/route columns
    COALESCE-fill either way (statement text is pinned by the SQL trace harness).

    ``cost_status`` is judged against the POST-update estimated AND actual dollars: an incoming
    ``'unknown'``/``'partial'`` stores ``'partial'`` when the row holds any priced spend, else
    ``'unknown'`` — so a NULL-keep write never relabels retained catalog spend as unknown (stranding
    it outside the reprice allowlist), a first actual of $5 arriving with 'unknown' turns partial,
    and an incoming 'partial' is not stored verbatim after a $0 replace (r6 round-4 finding 10)."""
    def add(col: str) -> str:  # "col + ?" / "COALESCE(col, 0) + ?" in delta mode, bare "?" otherwise
        return f"{col} + ?" if delta else "?"
    def add0(col: str) -> str:
        return f"COALESCE({col}, 0) + ?" if delta else "?"
    counters = "".join(f"                   {c} = {add(c)},\n" for c in _TOKEN_COUNTERS)
    flags = "".join(f"                   {f} = MAX(COALESCE({f}, 0), ?),\n" for f in _USAGE_UNKNOWN_FLAGS)
    snapshot = "".join(f"                   {c} = COALESCE(?, {c}),\n" for c in (*_LAST_TURN_FLAGS, *_LAST_TURN_COUNTERS))
    estimated = "COALESCE(estimated_cost_usd, 0) + COALESCE(?, 0)" if delta else "COALESCE(?, 0)"
    post_estimated = "COALESCE(estimated_cost_usd, 0) + COALESCE(?, 0)" if delta else "COALESCE(?, 0)"
    post_actual = "COALESCE(actual_cost_usd, 0) + ?" if delta else "?"
    return (
        "UPDATE sessions SET\n" + counters + flags + snapshot
        + f"""                   estimated_cost_usd = {estimated},
                   actual_cost_usd = CASE
                       WHEN ? IS NULL THEN actual_cost_usd
                       ELSE {add0("actual_cost_usd")}
                   END,
                   cost_status = CASE
                       WHEN ? IS NULL THEN cost_status
                       WHEN ? IN ('unknown', 'partial') THEN (
                           CASE WHEN {post_estimated} > 0
                                     OR CASE WHEN ? IS NULL
                                             THEN COALESCE(actual_cost_usd, 0)
                                             ELSE {post_actual} END > 0
                                THEN 'partial' ELSE 'unknown' END
                       )
                       ELSE ?
                   END,
                   cost_source = COALESCE(?, cost_source),
                   pricing_version = COALESCE(?, pricing_version),
                   billing_provider = COALESCE(billing_provider, ?),
                   billing_base_url = COALESCE(billing_base_url, ?),
                   billing_mode = COALESCE(billing_mode, ?),
                   model = COALESCE(model, ?),
                   api_call_count = {add0("api_call_count")}
                   WHERE id = ?"""
    )


_TOKEN_UPDATE_ABSOLUTE_SQL = _token_update_sql(delta=False)


_TOKEN_UPDATE_DELTA_SQL = _token_update_sql(delta=True)
# In a session's own file: the model column is ``state.db``'s, where the row guard has filled it before this runs.
_MODEL_FILL = "model = COALESCE(model, ?),"
# Rows a compaction or prune archived: the prompt-cache clock's durable context generation. Read about eight
# times per model call. The partial index holds every such row and ``active`` itself, so the pinned form reads
# no table row: on a session with 128,000 archived rows 8 ms, where ``compacted`` looked up row by row took 190 ms.
# Its OR term must repeat the index's WHERE clause as written, which is what proves ``compacted`` to SQLite.
_ARCHIVED_ROWS_INDEX = "idx_messages_display_page"
_ARCHIVED_ROWS_SQL = (f"SELECT COUNT(*) FROM messages INDEXED BY {_ARCHIVED_ROWS_INDEX}"
                      " WHERE session_id = ? AND active = 0 AND (active = 1 OR compacted = 1)")
_ARCHIVED_ROWS_UNINDEXED_SQL = "SELECT COUNT(*) FROM messages WHERE session_id = ? AND active = 0 AND compacted = 1"


def with_archived_rows_sql(run: Callable[[str], T]) -> T:
    """``run`` with the archived-rows count; again with the unpinned form on a store without the index
    (one an older build wrote, opened read-only and so never migrated)."""
    try:
        return run(_ARCHIVED_ROWS_SQL)
    except sqlite3.OperationalError as exc:
        if f"no such index: {_ARCHIVED_ROWS_INDEX}" not in str(exc):
            raise
        return run(_ARCHIVED_ROWS_UNINDEXED_SQL)


_MODEL_USAGE_UPSERT_SQL = """INSERT INTO session_model_usage (
                   session_id, model, billing_provider, billing_base_url, billing_mode,
                   task, api_call_count, input_tokens, output_tokens,
                   cache_read_tokens, cache_write_tokens, reasoning_tokens,
                   input_tokens_unknown, output_tokens_unknown,
                   cache_read_tokens_unknown, cache_write_tokens_unknown,
                   usage_unknown,
                   estimated_cost_usd, actual_cost_usd, cost_status, cost_source,
                   first_seen, last_seen, billing_name
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(session_id, model, billing_provider, billing_base_url, billing_mode, task)
               DO UPDATE SET
                   api_call_count = api_call_count + excluded.api_call_count,
                   input_tokens = input_tokens + excluded.input_tokens,
                   output_tokens = output_tokens + excluded.output_tokens,
                   cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens,
                   cache_write_tokens = cache_write_tokens + excluded.cache_write_tokens,
                   reasoning_tokens = reasoning_tokens + excluded.reasoning_tokens,
                   input_tokens_unknown = MAX(input_tokens_unknown, excluded.input_tokens_unknown),
                   output_tokens_unknown = MAX(output_tokens_unknown, excluded.output_tokens_unknown),
                   cache_read_tokens_unknown = MAX(cache_read_tokens_unknown, excluded.cache_read_tokens_unknown),
                   cache_write_tokens_unknown = MAX(cache_write_tokens_unknown, excluded.cache_write_tokens_unknown),
                   usage_unknown = MAX(usage_unknown, excluded.usage_unknown),
                   estimated_cost_usd = estimated_cost_usd + excluded.estimated_cost_usd,
                   actual_cost_usd = actual_cost_usd + excluded.actual_cost_usd,
                   -- Same rule as the sessions row, judged against THIS (model, provider, mode,
                   -- task) row's own dollars: the incoming status is session-wide, so a wholly
                   -- unpriced model must not inherit another model's spend and render "partial"
                   -- (r6 finding 1), and a row holding priced dollars is never relabelled 'unknown'.
                   cost_status = CASE
                       WHEN excluded.cost_status IS NULL THEN cost_status
                       WHEN excluded.cost_status IN ('unknown', 'partial') THEN (
                           CASE WHEN estimated_cost_usd + excluded.estimated_cost_usd > 0
                                     OR actual_cost_usd + excluded.actual_cost_usd > 0
                                THEN 'partial' ELSE 'unknown' END
                       )
                       ELSE excluded.cost_status
                   END,
                   cost_source = COALESCE(excluded.cost_source, cost_source),
                   last_seen = excluded.last_seen,
                   billing_name = COALESCE(excluded.billing_name, billing_name)"""


_MODEL_USAGE_FIELDS = frozenset((
    "model", "billing_provider", "billing_base_url", "billing_mode", "input_tokens", "output_tokens",
    "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "estimated_cost_usd",
    "actual_cost_usd", "cost_status", "cost_source", "api_call_count", "billing_name", *_USAGE_UNKNOWN_FLAGS))


def _flag(value) -> Optional[int]:
    """Bool -> the 0/1 the INTEGER flag columns store; None stays None (COALESCE keeps the row)."""
    return None if value is None else (1 if value else 0)


def update_session_billing_route(
    holder: StoreHolder, session_id: str, *, provider: str, base_url: str, billing_mode: Optional[str] = None,
) -> None:
    """Unconditionally set the billing route (``update_token_counts`` only COALESCE-fills
    NULLs) so the dashboard reflects the latest /model switch.

    Route writers never touch the stored prompt; ``_stored_prompt_matches_runtime`` decides staleness.

    See #48173, #48248.
    """
    # Barrier against queued token deltas — see update_session_model.
    holder.flush_token_counts()

    def _do(conn):
        conn.execute("""UPDATE sessions SET
                   billing_provider = ?,
                   billing_base_url = ?,
                   billing_mode = COALESCE(?, billing_mode)
                   WHERE id = ?""", (provider, base_url, billing_mode, session_id))
    holder._execute_write(_do)


def update_token_counts(
    holder: StoreHolder, session_id: str, input_tokens: int=0, output_tokens: int=0, model: str | None=None, cache_read_tokens: int=0,
    cache_write_tokens: int=0, reasoning_tokens: int=0, estimated_cost_usd: Optional[float]=None,
    actual_cost_usd: Optional[float]=None, cost_status: Optional[str]=None, cost_source: Optional[str]=None,
    pricing_version: Optional[str]=None, billing_provider: Optional[str]=None, billing_base_url: Optional[str]=None,
    billing_mode: Optional[str]=None, api_call_count: int=0, absolute: bool=False,
    last_turn_input_tokens: Optional[int]=None, last_turn_output_tokens: Optional[int]=None,
    last_turn_cache_read_tokens: Optional[int]=None, last_turn_cache_write_tokens: Optional[int]=None,
    last_turn_reasoning_tokens: Optional[int]=None,
    input_tokens_unknown: bool=False, output_tokens_unknown: bool=False, cache_read_tokens_unknown: bool=False,
    cache_write_tokens_unknown: bool=False, usage_unknown: bool=False,
    last_turn_input_tokens_unknown: Optional[bool]=None, last_turn_output_tokens_unknown: Optional[bool]=None,
    last_turn_cache_read_tokens_unknown: Optional[bool]=None,
    last_turn_cache_write_tokens_unknown: Optional[bool]=None, last_turn_usage_unknown: Optional[bool]=None,
    source: Optional[str]=None, task: str = "", prompt_cache_clock: Optional[str]=None,
    billing_name: Optional[str]=None,
) -> None:
    """Update totals and route attribution, ensuring the legacy missing-row backfill.
    *absolute*=False increments (per-API-call deltas, CLI path); *absolute*=True sets directly
    (gateway path, where the cached agent holds cumulative totals). ``source`` is the session's
    real surface for the row-existence guard; callers that don't know it leave the placeholder.
    ``last_turn_*``: the newest turn's token split (snapshot, last-non-None-wins; omitted leaves
    the stored one). ``*_unknown``: UNKNOWN != 0 provenance flags — absorbing on the session
    row and the per-model row, snapshot-valued on the ``last_turn_*_unknown`` columns.
    ``task`` names a per-turn route (``voice_chat``): its calls count in the session totals and
    land in ``session_model_usage`` under that task, but never become the session's recorded route.
    ``prompt_cache_clock`` (JSON of the latest prompt-cache event) replaces the stored one when given.
    ``billing_name`` labels the ``session_model_usage`` row only; the session row keeps the route."""
    values = dict(locals())
    values.pop('holder')
    values.pop('session_id')
    values.pop('source')
    guard_source = source or "unknown"
    guard_profile = _own_profile_name(holder)

    def _apply(conn) -> None:
        _update_token_counts_in_transaction(holder, conn, session_id, **values)

    def _apply_if_guard_noop(conn) -> bool:
        # Check and token write share one BEGIN IMMEDIATE: no writer can change the row between.
        if not _token_guard_is_noop(conn, session_id, guard_source, model, guard_profile):
            return False
        _apply(conn)
        return True

    # This is the call's first lock acquisition, which the guard upsert used to make with
    # transcript patience: keep that budget, or a queued delta is dropped after 20s of contention.
    if holder._execute_write(_apply_if_guard_noop, patience_s=holder._TRANSCRIPT_WRITE_PATIENCE_S):
        return
    # Ensure the row exists: under concurrent load create_session() may have failed on
    # locking, and the UPDATE would silently affect 0 rows. When this guard is the first
    # writer it must carry the agent's real source: the turn lease treats an existing row as
    # proof the create already happened, so the creator never returns to repair an anonymous
    # ``unknown`` placeholder and the session stays a phantom for life (#111999).
    _insert_session_row(home_of(holder), session_id, guard_source, model=model)
    holder._execute_write(_apply)


def _update_token_counts_in_transaction(
    holder: StoreHolder, conn, session_id: str, input_tokens: int=0, output_tokens: int=0, model: str | None=None, cache_read_tokens: int=0,
    cache_write_tokens: int=0, reasoning_tokens: int=0, estimated_cost_usd: Optional[float]=None,
    actual_cost_usd: Optional[float]=None, cost_status: Optional[str]=None, cost_source: Optional[str]=None,
    pricing_version: Optional[str]=None, billing_provider: Optional[str]=None, billing_base_url: Optional[str]=None,
    billing_mode: Optional[str]=None, api_call_count: int=0, absolute: bool=False,
    last_turn_input_tokens: Optional[int]=None, last_turn_output_tokens: Optional[int]=None,
    last_turn_cache_read_tokens: Optional[int]=None, last_turn_cache_write_tokens: Optional[int]=None,
    last_turn_reasoning_tokens: Optional[int]=None,
    input_tokens_unknown: bool=False, output_tokens_unknown: bool=False, cache_read_tokens_unknown: bool=False,
    cache_write_tokens_unknown: bool=False, usage_unknown: bool=False,
    last_turn_input_tokens_unknown: Optional[bool]=None, last_turn_output_tokens_unknown: Optional[bool]=None,
    last_turn_cache_read_tokens_unknown: Optional[bool]=None,
    last_turn_cache_write_tokens_unknown: Optional[bool]=None, last_turn_usage_unknown: Optional[bool]=None,
    task: str="",
    prompt_cache_clock: Optional[str]=None, billing_name: Optional[str]=None,
) -> None:
    usage = {k: v for k, v in locals().items() if k in _MODEL_USAGE_FIELDS}
    for f in _USAGE_UNKNOWN_FLAGS:
        usage[f] = bool(usage.get(f))
    sql = _TOKEN_UPDATE_ABSOLUTE_SQL if absolute else _TOKEN_UPDATE_DELTA_SQL
    in_file = in_session_file(conn)
    has_usage = bool(input_tokens or output_tokens or cache_read_tokens or cache_write_tokens or reasoning_tokens
                     or api_call_count or estimated_cost_usd)
    has_accounted_usage = bool(has_usage or actual_cost_usd)
    params = (
        input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens,
        _flag(bool(input_tokens_unknown)), _flag(bool(output_tokens_unknown)),
        _flag(bool(cache_read_tokens_unknown)), _flag(bool(cache_write_tokens_unknown)),
        _flag(bool(usage_unknown)),
        _flag(last_turn_input_tokens_unknown), _flag(last_turn_output_tokens_unknown),
        _flag(last_turn_cache_read_tokens_unknown), _flag(last_turn_cache_write_tokens_unknown),
        _flag(last_turn_usage_unknown),
        last_turn_input_tokens, last_turn_output_tokens, last_turn_cache_read_tokens,
        last_turn_cache_write_tokens, last_turn_reasoning_tokens,
        estimated_cost_usd, actual_cost_usd, actual_cost_usd,
        # cost_status CASE binds: (NULL?), (incomplete?), post-update estimated contribution,
        # (actual NULL?), actual contribution, value stored otherwise.
        cost_status, cost_status, estimated_cost_usd, actual_cost_usd, actual_cost_usd, cost_status,
        cost_source, pricing_version,
        billing_provider if has_accounted_usage else None,
        billing_base_url if has_accounted_usage else None,
        billing_mode if has_accounted_usage else None, model if has_accounted_usage else None,
        api_call_count, session_id)
    # Per-model attribution: the sessions row keeps one (model, provider) pair, so a
    # mid-session /model switch would attribute every token to the initial model. Only
    # the incremental path records here — absolute cumulative updates cannot be split
    # back into routes; Insights reconciles the residual instead.
    # ``update_token_counts`` is the single chokepoint every per-API-call delta flows through (CLI,
    # gateway, cron, delegated runs — see conversation_loop / codex_runtime), and each call carries the
    # model/provider *active at the time of that call*. Recording the per-call delta into
    # session_model_usage keyed by the live model preserves an accurate per-model breakdown regardless
    # of how many times the user switches. See #51607.
    record_model_usage = (not absolute) and has_usage

    row = conn.execute(
        "SELECT model, billing_provider, api_call_count FROM sessions WHERE id = ?", (session_id,),
    ).fetchone()
    existing = dict(row) if row is not None else {}
    # create_session records the requested route before any API call. If that fails
    # and fallback succeeds, the first accounted usage is the authoritative route;
    # after that keep the row as is (one row cannot represent mixed usage).
    first_accounted_route = (
        not task and int(existing.get("api_call_count") or 0) == 0 and has_accounted_usage and bool(model)
        and bool(billing_provider)
        and (existing.get("model") != model or existing.get("billing_provider") != billing_provider)
    )
    if first_accounted_route and in_file:
        # ``state.db`` first: a kill in between leaves a delta nobody was told is stored, and its next try finds the
        # same first call.
        home_of(holder)._write_sql("UPDATE sessions SET model = ? WHERE id = ?", (model, session_id))
        conn.execute("UPDATE sessions SET billing_provider = ?, billing_base_url = ?, billing_mode = ? WHERE id = ?",
                     (billing_provider, billing_base_url, billing_mode, session_id))
    elif first_accounted_route:
        conn.execute("""UPDATE sessions
                   SET model = ?, billing_provider = ?,
                   billing_base_url = ?, billing_mode = ?
                   WHERE id = ?""", (model, billing_provider, billing_base_url, billing_mode, session_id))
    if in_file:
        fill = sql[:sql.index(_MODEL_FILL)].count("?")
        sql, params = sql.replace(_MODEL_FILL, ""), params[:fill] + params[fill + 1:]
    conn.execute(sql, params)
    if prompt_cache_clock is not None:
        conn.execute("UPDATE sessions SET prompt_cache_clock = ? WHERE id = ?", (prompt_cache_clock, session_id))
    if record_model_usage:
        _record_model_usage(holder, conn, session_id, task=task, **usage)


def get_prompt_cache_clock(holder: StoreHolder, session_id: str) -> dict[str, Any]:
    """``{"clock": <stored JSON or None>, "last_assistant_at": <newest assistant row time or None>,
    "generation": prompt_cache_generation}``. ``last_assistant_at`` is the resume fallback for
    sessions stored before the clock existed, and only for sessions whose counters show the cache
    was ever read or written."""
    holder.flush_for_read()
    row = with_archived_rows_sql(lambda archived: holder._read_one(
        "SELECT s.prompt_cache_clock, CASE WHEN COALESCE(s.cache_read_tokens, 0) + COALESCE(s.cache_write_tokens, 0) > 0"
        " THEN (SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = s.id AND m.role = 'assistant'"
        f" AND m.active = 1) END, ({archived}) FROM sessions s WHERE s.id = ?", (session_id, session_id)))
    return {"clock": row[0], "last_assistant_at": row[1], "generation": int(row[2])} if row else {}


def prompt_cache_generation(holder: StoreHolder, session_id: str) -> int:
    """Durable context generation of *session_id* for the prompt-cache clock: how many rows a
    compaction, micro-compaction or tool-result prune archived (``active = 0, compacted = 1``).
    Every committed in-place rewrite of what the model sees archives at least one row and none
    is ever un-archived, so it only grows and survives restarts, unlike a compressor's
    in-process ``compression_count``. A rotating compaction moves to a new session id instead."""
    row = with_archived_rows_sql(lambda sql: holder._read_one(sql, (session_id,)))
    return int(row[0]) if row else 0


def _token_guard_is_noop(
    conn, session_id: str, source: str, model: Optional[str], profile_name: Optional[str],
) -> bool:
    """True when ``_insert_session_row(session_id, source, model=model, profile_name=profile_name)``
    would leave every column as stored. Mirrors that upsert's ON CONFLICT arms for the arguments
    the token guard passes (all others NULL): the ``unknown`` source placeholder repair, the
    COALESCE fills of ``model``/``profile_name`` (SQL NULL tests, so ``''`` is a value), the
    unset-surface fill of ``created_source``, and the two ``effective_last_active`` recomputes. No sessions parent/end_reason/
    model_config change, so the previous recency root equals the current one. On a no-op guard
    the upsert still rewrote the row and every sessions index entry (t_84b9f49a)."""
    row = conn.execute(
        "SELECT source, model, created_source, profile_name FROM sessions WHERE id = ?", (session_id,),
    ).fetchone()
    if row is None:
        return False
    if row["source"] == "unknown" and source != "unknown":
        return False
    if row["model"] is None and model is not None:
        return False
    # The upsert replaces an unset surface (NULL/''/'unknown'/'local') with any source but 'local'.
    if (row["created_source"] in _UNSET_CREATED_SOURCES and source != "local"
            and source != row["created_source"]):
        return False
    if row["profile_name"] is None and profile_name is not None:
        return False
    root_id = _resolve_effective_last_active_root(conn, session_id)
    for sid in dict.fromkeys([session_id, root_id]):
        if not sid:
            continue
        stored = conn.execute(
            "SELECT effective_last_active FROM sessions WHERE id = ?", (sid,),
        ).fetchone()
        if stored is None or stored[0] != _expected_effective_last_active(conn, sid):
            return False
    return True


def _record_model_usage(
    holder: StoreHolder, conn, session_id: str, *, model: Optional[str]=None, billing_provider: Optional[str]=None,
    billing_base_url: Optional[str]=None, billing_mode: Optional[str]=None, input_tokens: int=0,
    output_tokens: int=0, cache_read_tokens: int=0, cache_write_tokens: int=0, reasoning_tokens: int=0,
    estimated_cost_usd: Optional[float]=None, actual_cost_usd: Optional[float]=None,
    cost_status: Optional[str]=None, cost_source: Optional[str]=None, api_call_count: int=0, task: str="",
    input_tokens_unknown: bool=False, output_tokens_unknown: bool=False, cache_read_tokens_unknown: bool=False,
    cache_write_tokens_unknown: bool=False, usage_unknown: bool=False, billing_name: Optional[str]=None,
) -> None:
    """Accumulate a per-API-call usage delta into session_model_usage, inside the caller's
    write txn after the ``sessions`` UPDATE. A missing model/provider falls back to
    the session row — except for aux rows (``task`` set), which must NOT inherit the
    main-loop route (vision on gemini while the main loop runs anthropic): missing
    info stays 'unknown'/empty.

    ``task`` distinguishes what kind of work consumed the tokens: ``''`` (empty) is the main agent loop;
    auxiliary calls record their task name (``vision``, ``compression``, ``title_generation``, ...) via
    :meth:`record_auxiliary_usage` (issue #23270).
    """
    row = conn.execute(
        "SELECT model, billing_provider, billing_base_url, billing_mode FROM sessions WHERE id = ?", (session_id,),
    ).fetchone()
    sess = dict(row) if (row is not None and not task) else {}
    counts = [v or 0 for v in (input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens)]
    # Absorbing per bucket: MAX over the accumulated flag and this delta's, so one unmeasured call
    # latches the bucket. UNKNOWN != 0 — the int columns above keep summing regardless.
    flags = [1 if v else 0 for v in (input_tokens_unknown, output_tokens_unknown, cache_read_tokens_unknown,
                                     cache_write_tokens_unknown, usage_unknown)]
    estimated, actual = float(estimated_cost_usd or 0.0), float(actual_cost_usd or 0.0)
    # A row's FIRST write cannot be "partial": there is no prior spend on this (model, provider,
    # mode, task) to be partial about. The incoming status is session-scoped, so scope it to this
    # row's own dollars (r6 finding 1).
    if cost_status in ("unknown", "partial"):
        cost_status = "partial" if (estimated > 0 or actual > 0) else "unknown"
    now = time.time()
    conn.execute(_MODEL_USAGE_UPSERT_SQL, (
        session_id, model or sess.get("model") or "unknown",
        billing_provider or sess.get("billing_provider") or "",
        billing_base_url or sess.get("billing_base_url") or "",
        billing_mode or sess.get("billing_mode") or "", task or "", api_call_count or 0, *counts, *flags,
        estimated, actual, cost_status, cost_source, now, now, billing_name or None))


def record_auxiliary_usage(
    holder: StoreHolder, session_id: str, task: str, *, model: Optional[str]=None, billing_provider: Optional[str]=None,
    billing_base_url: Optional[str]=None, input_tokens: int=0, output_tokens: int=0, cache_read_tokens: int=0,
    cache_write_tokens: int=0, reasoning_tokens: int=0, estimated_cost_usd: Optional[float]=None,
    api_call_count: int=1, input_tokens_unknown: bool=False, output_tokens_unknown: bool=False,
    cache_read_tokens_unknown: bool=False, cache_write_tokens_unknown: bool=False, usage_unknown: bool=False,
) -> None:
    """Record an auxiliary LLM call's usage (vision, compression, title generation, ...)
    as a per-(model, provider, task) delta in ``session_model_usage`` WITHOUT touching
    the ``sessions`` summary row (the gateway overwrites those counters with absolute
    main-loop totals). ``api_call_count`` may aggregate N calls. Best-effort.

    See #23270.
    Background-review forks record an aggregate of N fork API calls in one write with
    ``task='background_review'`` (issue #87250).
    """
    usage = {k: v for k, v in locals().items() if k in _MODEL_USAGE_FIELDS}
    if not session_id or not task:
        return
    usage["api_call_count"] = 1 if api_call_count is None else int(api_call_count)
    for f in _USAGE_UNKNOWN_FLAGS:
        usage[f] = bool(usage.get(f))
    # FK to sessions.id. A missing row is inserted as the ``unknown`` placeholder, which
    # the creator upsert later replaces. An existing row keeps source and created_source,
    # including a NULL surface update_token_counts can still fill; the UPDATE below only
    # fills a NULL profile_name, without writing ``unknown`` anywhere.
    from persistence.sqlite.conversation._store.worker_lifecycle import insert_session_row_in_transaction

    def _write(conn):
        if conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
            insert_session_row_in_transaction(holder, conn, session_id, "unknown")
            _recompute_effective_last_active_for_session(conn, session_id)
        elif own_profile := _own_profile_name(holder):
            conn.execute(
                "UPDATE sessions SET profile_name=? WHERE id=? AND profile_name IS NULL",
                (own_profile, session_id))
        _record_model_usage(holder, conn, session_id, task=task, **usage)

    def _in_file(conn):
        if not in_session_file(conn):
            return _write(conn)
        row = conn.execute("SELECT profile_name FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row["profile_name"] is None and (own_profile := _own_profile_name(holder)):
            home_of(holder)._write_sql("UPDATE sessions SET profile_name=? WHERE id=? AND profile_name IS NULL",
                                       (own_profile, session_id))
        _record_model_usage(holder, conn, session_id, task=task, **usage)
    holder._execute_write(_in_file, patience_s=holder._TRANSCRIPT_WRITE_PATIENCE_S)


def auxiliary_usage_by_task(holder: StoreHolder, session_id: str) -> dict[str, dict[str, float]]:
    """Per-task auxiliary usage (``task != ''``: vision, compression, title_generation, ...) summed
    over the session's compression lineage. Aux calls bill to the id the turn STARTED with while
    compression mints child ids mid-turn, so a single-id read misses rows (#112848)."""
    if not session_id:
        return {}
    chain = _session_lineage_root_to_tip(holder, session_id)
    # An explicit ``/branch`` copy owns its spend: cut the walk at the nearest branch node so a
    # resumed branch never absorbs aux rows billed to its source (hermes_state_messages does the same).
    for i in range(len(chain) - 1, -1, -1):
        if _is_explicit_branch_session(holder, chain[i]):
            chain = chain[i:]
            break
    rows = holder._read_all(
        f"""SELECT task,
                       COALESCE(SUM(api_call_count), 0) AS api_calls,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                       COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                       COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                       COALESCE(SUM(estimated_cost_usd), 0) AS estimated_cost_usd
                  FROM session_model_usage
                 WHERE session_id IN ({','.join('?' * len(chain))}) AND task != ''
                 GROUP BY task""",
        chain,
    )
    return {row["task"]: {k: row[k] for k in row.keys() if k != "task"} for row in rows}


def usage_totals(holder: StoreHolder, *, min_message_count: int = 1, include_archived: bool = False) -> dict[str, float]:
    """Tokens and spend across the whole store (one scan), so the sidebar total does not
    shrink with paging. Spend prefers the billed figure over the estimate."""
    where = ["parent_session_id IS NULL", "message_count >= ?"]
    params: list[Any] = [min_message_count]
    if not include_archived:
        where.append("COALESCE(archived, 0) = 0")
    row = holder._read_one(f"""
            SELECT COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(actual_cost_usd, estimated_cost_usd, 0)), 0)
              FROM sessions
             WHERE {' AND '.join(where)}
            """, params)
    if row is None:
        return {"tokens": 0, "cost_usd": 0.0}
    return {"tokens": int(row[0] or 0), "cost_usd": float(row[1] or 0.0)}
