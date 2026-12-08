from __future__ import annotations

"""Immutable-first message store — the source of truth.

Every message is persisted durably in SQLite. The normal model is append-only,
with one narrow opt-in exception: already-externalized summarized tool-result
rows may be rewritten to compact GC tombstones while preserving the original
row identity (`store_id`) for DAG/source lookup.
"""


import functools
import json
import logging
import math
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .db_bootstrap import (
    ExternalContentFtsSpec,
    add_column_if_missing,
    configure_connection,
    ensure_external_content_fts,
    is_migration_step_complete,
    mark_migration_step_complete,
    refuse_schema_version_too_new,
    run_versioned_migrations,
)
from .config import LCMConfig
from .tail_check import maybe_check_store_tail
from .ingest_protection import (
    protect_message_for_ingest,
    protect_messages_for_ingest,
    redact_sensitive_value,
)
from .search_query import (
    build_snippet,
    compute_search_candidate_cap,
    compute_directness_rank_bonus_upper_bound,
    compute_directness_score,
    compute_like_fallback_fetch_limit,
    compute_search_fetch_limit,
    contains_risky_fts_ascii,
    count_term_matches,
    escape_like,
    extract_quoted_phrases,
    extract_search_terms,
    normalize_search_sort,
    requires_like_fallback,
    sanitize_fts5_query,
    sanitize_like_query,
    AGE_DECAY_RATE,
    should_apply_directness_rank_adjustment,
)
from .message_content import normalize_content_value as _normalize_content_value
from .secret_mask import mask_for_storage_safe
from .externalize import has_masked_payload_ref
from .storage_security import RowCipher, ensure_lcm_file_permissions
from .tokens import count_message_tokens
from .sqlite_util import StoreClosed, guard_connection  # noqa: F401  (StoreClosed re-exported)

logger = logging.getLogger(__name__)


def _open_conn(method):
    """Run ``method`` under ``_write_lock`` against a live connection, else raise ``StoreClosed``.

    ``close()`` takes the same lock, so it can never run while another thread is inside an
    ``execute`` on the shared ``check_same_thread=False`` connection: closing a connection mid-
    execute is a use-after-free in ``_sqlite3`` (gateway SIGSEGV 2026-11-02 06:50, t_055f9d8d).
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._write_lock:
            if self._conn is None:
                raise StoreClosed(f"LCM message store {self.db_path} is closed")
            return method(self, *args, **kwargs)

    return wrapper


def _coerce_ts(value: Any) -> float:
    """Resolve a message's timestamp for ingest.

    Replayed rows (restored from the durable transcript) carry their real
    arrival ``timestamp``; preserve it so a restart/session-bind replay does
    not re-stamp the whole batch with one ``time.time()`` instant (the
    timestamp-collapse bug). A genuinely-new live message has no usable
    ``timestamp`` and falls back to now. Non-numeric / None / <=0 values are
    treated as missing (a real message is never legitimately stamped 0) and
    fall back to now — never crash, never write a 1970 epoch.
    """
    if value is None:
        return time.time()
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return time.time()
    # reject NaN / inf / non-positive
    if ts > 0 and ts == ts and ts != float("inf"):
        return ts
    return time.time()



_MESSAGE_ROLE_BIAS_SQL = "CASE m.role WHEN 'user' THEN 0 WHEN 'assistant' THEN 1 WHEN 'tool' THEN 2 ELSE 1 END"
_MESSAGE_SELECT_COLUMNS = (
    "store_id, session_id, source, role, content, tool_call_id, "
    "tool_calls, tool_name, timestamp, token_estimate, pinned, conversation_id, "
    "ingested_at, observed_at, observed_at_source"
)
_MESSAGE_SELECT_COLUMN_COUNT = len(_MESSAGE_SELECT_COLUMNS.split(","))
# Session-scoped reads see only the LOGICAL transcript. The replay-block dedup
# migration soft-hides non-canonical replay copies by setting ``superseded_by``;
# those copies sit at the HIGH store_ids (the session tail), so a read that
# includes them feeds hidden rows into re-bind reconcile, compaction, counts and
# token totals. Every per-session read must carry this predicate (the partial
# index ``idx_msg_session_visible`` keeps it index-driven). Reads by explicit
# store_id and whole-corpus coverage scans stay raw on purpose.
_VISIBLE_MESSAGE_CLAUSE = "superseded_by IS NULL"
_UNKNOWN_SOURCE = "unknown"


def _legacy_blank_source_clause(column: str) -> str:
    # SQLite TRIM() only strips spaces unless given an explicit character set.
    # Match Python's write-time `str.strip()` behavior for common ASCII whitespace
    # so legacy tabs/newlines do not become a fake attributed source bucket.
    whitespace_chars = "char(9) || char(10) || char(11) || char(12) || char(13) || char(32)"
    return f"({column} IS NULL OR TRIM({column}, {whitespace_chars}) = '')"


def _normalize_source_value(source: str | None) -> str:
    normalized = (source or "").strip()
    return normalized or _UNKNOWN_SOURCE


def _index_safe_text(value: Any, config: LCMConfig) -> str | None:
    redacted = redact_sensitive_value(value, config, parse_json_strings=False)
    return _normalize_content_value(redacted)


def _mask_row_values(config: LCMConfig, content: str | None, search_content: str | None,
                     tool_calls: str | None) -> tuple[str | None, str | None, str | None]:
    """Mask key shapes in the three stored text columns before encryption (t_1481197e).

    Same masker as the read path (secret_mask.mask_text: agent.redact, JSON-aware), written as same-length
    non-reusable labels so every offset into the row stays valid. ``ingest_key_mask_enabled: false`` turns it off.
    """
    if not _ingest_mask_on(config):
        return content, search_content, tool_calls
    masked_content = mask_for_storage_safe(content) if content else content
    if search_content == content:
        masked_search = masked_content
    else:
        masked_search = mask_for_storage_safe(search_content) if search_content else search_content
    masked_tool_calls = mask_for_storage_safe(tool_calls) if tool_calls else tool_calls
    return masked_content, masked_search, masked_tool_calls


def _ingest_mask_on(config: LCMConfig | None) -> bool:
    return bool(getattr(config, "ingest_key_mask_enabled", True))


def _kept_replay_digest(config: LCMConfig | None, digest: str | None, before: tuple, after: tuple) -> str | None:
    """The raw replay digest to save with a row: only when the mask is on and the row (or a payload its placeholder
    points at) was saved with something masked. NULL otherwise, so an unmasked row compares raw as before."""
    if not digest or not _ingest_mask_on(config):
        return None
    if before != after or has_masked_payload_ref(after[0], after[2]):
        return digest
    return None


def _encrypted_or_plain(cipher: RowCipher, value: str | None, *, field: str) -> str | None:
    return cipher.encrypt_text(value, field=field)


def _normalize_conversation_id_value(conversation_id: str | None) -> str:
    return (conversation_id or "").strip()


def _normalize_observed_at(value: Any) -> float | None:
    """Return a trustworthy host/source timestamp without inventing one.

    Numeric Unix seconds and timezone-aware ISO-8601 strings are accepted.
    Naive wall-clock strings, booleans, non-finite values, and non-positive
    values are rejected so LCM write time is never silently relabelled as
    source observation time.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        observed_at = float(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            observed_at = float(raw)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
            observed_at = parsed.timestamp()
    else:
        return None
    if not math.isfinite(observed_at) or observed_at <= 0:
        return None
    try:
        datetime.fromtimestamp(observed_at, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None
    return observed_at


def _source_filter_clause(column: str, source: str | None) -> tuple[str | None, list[str]]:
    normalized = _normalize_source_value(source) if source is not None else ""
    if not normalized:
        return None, []
    if normalized == _UNKNOWN_SOURCE:
        return f"({column} = ? OR {_legacy_blank_source_clause(column)})", [_UNKNOWN_SOURCE]
    return f"{column} = ?", [normalized]


def _conversation_filter_clause(column: str, conversation_id: str | None) -> tuple[str | None, list[str]]:
    normalized = _normalize_conversation_id_value(conversation_id)
    if not normalized:
        return None, []
    return f"{column} = ?", [normalized]


def _message_role_bias(role: str | None) -> float:
    if role == "user":
        return 0.0
    if role == "assistant":
        return 1.0
    if role == "tool":
        return 2.0
    return 1.0


def _message_directness_score(role: str | None, content: str | None, terms: List[str], phrases: List[str] | None = None) -> float:
    score = compute_directness_score(content or "", terms, phrases)
    if role == "tool":
        stripped = (content or "").lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            score -= 4.0
    return score


def _build_search_order_by(
    sort: str | None,
    timestamp_expr: str,
    role_penalty_expr: str | None = None,
) -> str:
    normalized = normalize_search_sort(sort)
    order_parts: list[str] = []
    if normalized == "relevance":
        if role_penalty_expr:
            order_parts.extend(["rank ASC", f"{role_penalty_expr} ASC", f"{timestamp_expr} DESC"])
        else:
            order_parts.extend(["rank ASC", f"{timestamp_expr} DESC"])
        return ", ".join(order_parts)
    if normalized == "hybrid":
        blended = f"(rank / (1 + (MAX(0.0, ((strftime('%s','now') - {timestamp_expr}) / 3600.0)) * {AGE_DECAY_RATE})))"
        if role_penalty_expr:
            order_parts.extend([f"{blended} ASC", f"{role_penalty_expr} ASC", f"{timestamp_expr} DESC"])
        else:
            order_parts.extend([f"{blended} ASC", f"{timestamp_expr} DESC"])
        return ", ".join(order_parts)
    order_parts.append(f"{timestamp_expr} DESC")
    if role_penalty_expr:
        order_parts.append(f"{role_penalty_expr} ASC")
    order_parts.append("rank ASC")
    return ", ".join(order_parts)


def _fallback_result_sort_key(result: Dict[str, Any], sort: str | None) -> tuple[float, float, float, float]:
    normalized = normalize_search_sort(sort)
    score = float(result.get("_fallback_score") or 0.0)
    directness = float(result.get("_directness_score") or 0.0)
    timestamp = float(result.get("timestamp") or 0.0)
    role_bias = _message_role_bias(result.get("role"))

    if normalized == "relevance":
        return (-score, -directness, role_bias, -timestamp)
    if normalized == "hybrid":
        age_hours = max(0.0, (time.time() - timestamp) / 3600.0)
        blended = score / (1 + (age_hours * AGE_DECAY_RATE))
        return (-blended, -directness, role_bias, -timestamp)
    return (-timestamp, role_bias, -score, -directness)


def _fts_result_sort_key(result: Dict[str, Any], sort: str | None) -> tuple[float, float, float, float]:
    normalized = normalize_search_sort(sort)
    rank = result.get("search_rank")
    rank_value = float(rank) if rank is not None else float("inf")
    directness = float(result.get("_directness_score") or 0.0)
    timestamp = float(result.get("timestamp") or 0.0)
    role_bias = _message_role_bias(result.get("role"))

    if normalized == "relevance":
        return (rank_value, -directness, role_bias, -timestamp)
    if normalized == "hybrid":
        age_hours = max(0.0, (time.time() - timestamp) / 3600.0)
        blended = rank_value / (1 + (age_hours * AGE_DECAY_RATE)) if rank is not None else float("inf")
        return (blended, -directness, role_bias, -timestamp)
    return (-timestamp, role_bias, rank_value, 0.0)


def _fts_primary_value(result: Dict[str, Any], sort: str | None) -> float:
    normalized = normalize_search_sort(sort)
    rank = result.get("search_rank")
    rank_value = float(rank) if rank is not None else float("inf")
    if normalized == "hybrid":
        timestamp = float(result.get("timestamp") or 0.0)
        age_hours = max(0.0, (time.time() - timestamp) / 3600.0)
        return rank_value / (1 + (age_hours * AGE_DECAY_RATE)) if rank is not None else float("inf")
    return rank_value


def build_message_fts_spec() -> ExternalContentFtsSpec:
    return ExternalContentFtsSpec(
        table_name="messages_fts",
        content_table="messages",
        content_rowid="store_id",
        indexed_column="search_content",
        trigger_sqls=(
            # The FTS5 external-content table maps to `search_content`, so the
            # triggers MUST insert exactly that column's value. Using a
            # COALESCE(search_content, content) fallback writes a different
            # value than FTS5 recomputes on integrity-check/rebuild, which
            # surfaces as "database disk image is malformed" for any row
            # inserted with a NULL search_content (e.g. raw legacy INSERTs).
            # Populate `search_content` for rows inserted WITHOUT it (raw SQL /
            # legacy writers). This must run BEFORE the FTS insert trigger so
            # the index and the mapped column always agree — otherwise FTS5
            # recomputes a different value on integrity-check and reports
            # "database disk image is malformed". MessageStore.append() sets
            # search_content itself (redacted/plaintext), so this only fires for
            # writers that bypass it, where `content` is plaintext by definition.
            """
            CREATE TRIGGER IF NOT EXISTS msg_search_content_default
                AFTER INSERT ON messages
                WHEN new.search_content IS NULL AND new.content IS NOT NULL
                BEGIN
                UPDATE messages SET search_content = new.content
                    WHERE store_id = new.store_id;
            END;
            """,
            """
            CREATE TRIGGER IF NOT EXISTS msg_fts_insert
                AFTER INSERT ON messages BEGIN
                INSERT INTO messages_fts(rowid, search_content)
                    VALUES (new.store_id, new.search_content);
            END;
            """,
            """
            CREATE TRIGGER IF NOT EXISTS msg_fts_delete
                AFTER DELETE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, search_content)
                    VALUES('delete', old.store_id, old.search_content);
            END;
            """,
            """
            CREATE TRIGGER IF NOT EXISTS msg_fts_update
                AFTER UPDATE OF search_content ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, search_content)
                    VALUES('delete', old.store_id, old.search_content);
                INSERT INTO messages_fts(rowid, search_content)
                    VALUES (new.store_id, new.search_content);
            END;
            """,
        ),
    )


_INGESTED_AT_BACKFILL_STEP = "messages_ingested_at_backfill_v1"
# The undecryptable-row backfill notice is logged once per process (it recurs at every engine start).
_UNDECRYPTABLE_LOGGED = False


class MessageStore:
    """SQLite-backed immutable message store."""

    def __init__(self, db_path: str | Path, *, ingest_protection_config=None, hermes_home: str = ""):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        ensure_lcm_file_permissions(self.db_path)
        self._ingest_protection_config = ingest_protection_config or LCMConfig(database_path=str(self.db_path))
        self._hermes_home = hermes_home or str(self.db_path.parent)
        self._cipher = RowCipher.from_config(
            self._ingest_protection_config,
            hermes_home=self._hermes_home,
            db_path=self.db_path,
        )
        self._conn: Optional[sqlite3.Connection] = None
        # Open-time tail check verdict (tail_check.py); None when no check was due.
        self.tail_health: Optional[Dict[str, Any]] = None
        # ``self._conn`` is shared across threads (the connection is opened with
        # ``check_same_thread=False``). SQLite's own C-level mutex serializes
        # statements at the engine layer, but the Python ``sqlite3`` module
        # releases the GIL while the C call runs. Under heavy thread contention
        # with concurrent HTTPS clients in the same process, downstream
        # operators have observed on-disk corruption that is consistent with
        # external bytes landing inside SQLite's write path (e.g. the first
        # 28 bytes of the database file replaced with a TLS record header +
        # ciphertext while the "SQLit" magic remains intact).
        #
        # This re-entrant lock is defense-in-depth: it forces all write call
        # sites that use ``self._conn`` to be serialized at the Python layer,
        # eliminating any window where Python-side buffer reuse or memory
        # aliasing could intersect SQLite's flush of a write. It does not
        # change semantics for single-threaded callers and adds only a single
        # uncontended ``RLock.acquire``/``release`` pair per operation.
        self._write_lock = threading.RLock()
        self._init_db()

    def _init_db(self):
        self._conn = guard_connection(sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False))
        refuse_schema_version_too_new(self._conn)
        configure_connection(self._conn)
        # Fork (t_ba5a93d0): keep this connection's temp storage in RAM. Every ingest INSERT runs
        # the msg_fts_insert trigger inside the batch transaction, so SQLite gives it a statement
        # journal, and past 64 KiB that journal spilled to an etilqs_* file: ~10.6 GB/day of SSD
        # writes from the Studio's default gateway. Bound, measured replaying 3,000 real rows on a
        # copy of the 14 GB lcm.db: largest single statement journal 0.44 MB; WAL bytes unchanged.
        # Searches on this connection now sort in RAM as well: at most 75 MB per call over 24 real
        # queries (with temp files they wrote up to 8.2 GB per call); results identical.
        self._conn.execute("PRAGMA temp_store = MEMORY")
        # After an unclean gateway exit, read back the tail the last checkpoints
        # wrote before any schema write touches it (t_6314cc2f). Bounded, never raises.
        self.tail_health = maybe_check_store_tail(self._conn, self.db_path, self._hermes_home)
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS messages (
                store_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                source TEXT DEFAULT '',
                conversation_id TEXT DEFAULT '',
                role TEXT NOT NULL,
                content TEXT,
                search_content TEXT,
                tool_call_id TEXT,
                tool_calls TEXT,
                tool_name TEXT,
                timestamp REAL NOT NULL,
                token_estimate INTEGER DEFAULT 0,
                pinned INTEGER DEFAULT 0,
                ingested_at REAL,
                observed_at REAL,
                observed_at_source TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_msg_session
                ON messages(session_id, store_id);
            CREATE INDEX IF NOT EXISTS idx_msg_session_ts
                ON messages(session_id, timestamp);

            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT
            );
        """)
        # Init ordering is load-bearing, both ways (2026-07-25 incident):
        #  1. ADD the search_content column first (bare ALTER; fires no
        #     triggers) — the FTS rebuild below reads it from `messages`,
        #     so a never-migrated DB needs the column to exist.
        #  2. Backfill legacy NULL rows BEFORE the FTS/trigger repair. The
        #     backfill runs with triggers absent-or-stale, so it is guarded
        #     (see _backfill_search_content) and degrades instead of killing
        #     construction. Doing it first means the external-content FTS
        #     rebuild in step 3 indexes POPULATED search_content — rebuilding
        #     first left every legacy row NULL in the index (search returned 0).
        #  3. THEN repair/verify the FTS table + triggers and rebuild the index
        #     over the now-populated column — on a drifted messages_fts (old
        #     `content` virtual-table column under new `search_content`
        #     triggers) this self-heals rather than raising (live fleet: every
        #     session silently fell back to the built-in compressor).
        self._ensure_search_content_column()
        self._backfill_search_content()
        ensure_external_content_fts(
            self._conn,
            build_message_fts_spec(),
        )
        run_versioned_migrations(self._conn)
        self._ensure_source_column()
        self._ensure_conversation_id_column()
        self._ensure_time_contract_columns()
        self._ensure_replay_digest_column()
        self._conn.commit()
        ensure_lcm_file_permissions(self.db_path)

    def _ensure_search_content_column(self) -> None:
        """Add the ``search_content`` column if missing (split from the
        backfill so the FTS self-heal can run between them — see init).

        Also creates the PARTIAL index the backfill probe needs. Without it
        ``WHERE search_content IS NULL`` is a full-table scan on every boot —
        measured 2026-09-22 on the Mac Studio: 10.9 GB / 2.5 M rows, ~21 min on a
        contended disk, inside the process-wide engine-load lock, with all 8 turn
        slots of the default gateway parked behind it and the user reading it as
        "Apollo is frozen". The index only holds rows that still NEED backfill,
        so on a healthy DB it is empty and the probe is O(1).
        """
        assert self._conn is not None
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(messages)").fetchall()
        }
        if "search_content" not in columns:
            self._conn.execute("ALTER TABLE messages ADD COLUMN search_content TEXT")
        # Idempotent; building it once on a large legacy DB is a single scan,
        # after which every boot's probe reads an (almost always) empty index.
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_msg_search_content_null "
            "ON messages(store_id) WHERE search_content IS NULL"
        )

    # Rows per UPDATE transaction during a real backfill. Bounded so a restart
    # mid-backfill keeps what was done (the old loop committed only at the very
    # end of init, so a kill re-did all of it next boot).
    BACKFILL_BATCH_ROWS = 2000

    def _backfill_search_content(self) -> None:
        """Backfill NULL ``search_content`` rows. Runs AFTER the FTS self-heal
        because these UPDATEs fire ``msg_fts_update``.

        A legacy DB can reach here with no ``messages_fts`` at all (the FTS
        repair only builds one when the schema declares it). The UPDATE would
        then fire a trigger against a missing shadow table and surface as
        ``database disk image is malformed``, killing store construction — so
        skip the backfill entirely when the index is absent; it is rebuilt (and
        backfilled) the next time the FTS table is created.

        Cost contract: the presence probe uses the partial index from
        ``_ensure_search_content_column`` (O(1) when nothing is pending); real
        work is batched and committed per BACKFILL_BATCH_ROWS so it is
        restart-safe and never holds one giant transaction.
        """
        assert self._conn is not None
        has_fts = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'"
        ).fetchone()
        if not has_fts:
            return
        # O(1) on the partial index: nothing pending -> nothing to do.
        if self._conn.execute(
            "SELECT 1 FROM messages WHERE search_content IS NULL LIMIT 1"
        ).fetchone() is None:
            return
        done = 0
        while True:
            rows = self._conn.execute(
                "SELECT store_id, content FROM messages WHERE search_content IS NULL "
                "LIMIT ?",
                (self.BACKFILL_BATCH_ROWS,),
            ).fetchall()
            if not rows:
                break
            for store_id, content in rows:
                if content is None:
                    # NULL content (e.g. a session_meta row) has nothing to index. Write '' once so the row
                    # leaves the pending set; left NULL it was re-selected and logged on every engine start.
                    search_content = ""
                else:
                    try:
                        plain_content = self._cipher.decrypt_text(content, field="content")
                        search_content = _index_safe_text(plain_content, self._ingest_protection_config)
                    except RuntimeError:
                        search_content = None
                if search_content is None:
                    # Undecryptable row: search_content is ALREADY NULL. Writing
                    # NULL over NULL is a no-op for the row but fires
                    # ``msg_fts_update`` (delete + re-insert into the FTS5
                    # index). On the fleet DB (3 such rows, 2.5 M-doc index)
                    # that trigger write cost 4-57 s per boot holding the
                    # write lock — on EVERY engine load, since the rows stay
                    # NULL forever. Leave them alone; the loop's no-progress
                    # guard below terminates the pass.
                    continue
                try:
                    self._conn.execute(
                        "UPDATE messages SET search_content = ? WHERE store_id = ?",
                        (search_content, store_id),
                    )
                except sqlite3.DatabaseError as exc:
                    # The UPDATE fires msg_fts_update. On a legacy/drifted DB whose
                    # FTS shadow tables are missing or corrupt this raises
                    # "database disk image is malformed" — which must NOT kill store
                    # construction (the whole engine would fall back to the built-in
                    # compressor). Degrade: leave search_content NULL; the search
                    # path already falls back to LIKE, and the next successful FTS
                    # rebuild backfills it.
                    logger.warning(
                        "search_content backfill skipped for store_id=%s (FTS index unusable): %s",
                        store_id,
                        exc,
                    )
                    self._conn.commit()
                    return
            # A row whose decrypt failed stays NULL and would be re-selected
            # forever; the batch loop would spin. Stop when a batch made no progress.
            still_null = self._conn.execute(
                "SELECT count(*) FROM messages WHERE search_content IS NULL AND store_id IN (%s)"
                % ",".join("?" * len(rows)),
                [r[0] for r in rows],
            ).fetchone()[0]
            self._conn.commit()
            done += len(rows) - still_null
            if still_null == len(rows):
                # These rows are re-selected at every engine start; say so once per process, not per start.
                global _UNDECRYPTABLE_LOGGED
                if not _UNDECRYPTABLE_LOGGED:
                    _UNDECRYPTABLE_LOGGED = True
                    logger.info(
                        "search_content backfill: %d row(s) undecryptable, leaving NULL", still_null
                    )
                break
        if done:
            logger.info("search_content backfill: populated %d row(s)", done)

    def _ensure_storage_columns(self) -> None:
        """Back-compat shim: column-add + backfill in one call (old order).

        Init no longer calls this (it needs the FTS self-heal between the two
        halves); kept for any external caller.
        """
        self._ensure_search_content_column()
        self._backfill_search_content()

    def _ensure_source_column(self) -> None:
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(messages)").fetchall()
        }
        add_column_if_missing(
            self._conn, columns, "source",
            "ALTER TABLE messages ADD COLUMN source TEXT DEFAULT ''",
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_msg_source_session ON messages(source, session_id, store_id)"
        )

    def _ensure_conversation_id_column(self) -> None:
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(messages)").fetchall()
        }
        add_column_if_missing(
            self._conn, columns, "conversation_id",
            "ALTER TABLE messages ADD COLUMN conversation_id TEXT DEFAULT ''",
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_msg_conversation_session ON messages(conversation_id, session_id, store_id)"
        )

    def _ensure_replay_digest_column(self) -> None:
        """Additive, nullable ``replay_digest`` (t_1481197e): sha256 of a row's RAW replay identity, kept only on
        rows saved with keys masked. No backfill: older rows are NULL and still compare raw."""
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(messages)").fetchall()
        }
        add_column_if_missing(
            self._conn,
            columns,
            "replay_digest",
            "ALTER TABLE messages ADD COLUMN replay_digest TEXT",
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_msg_replay_digest ON messages(store_id, replay_digest) "
            "WHERE replay_digest IS NOT NULL"
        )

    @_open_conn
    def replay_digests_after(self, store_id: int) -> List[tuple]:
        """(store_id, replay_digest) of every row past ``store_id`` that has one (partial index; few rows)."""
        return self._conn.execute(
            "SELECT store_id, replay_digest FROM messages WHERE replay_digest IS NOT NULL AND store_id > ? "
            "ORDER BY store_id",
            (int(store_id or 0),),
        ).fetchall()

    def _ensure_time_contract_columns(self) -> None:
        """Add the backward-compatible V4.2 source-time sidecar columns.

        ``timestamp`` remains the historical LCM write timestamp. Existing
        rows receive only an ``ingested_at`` copy; their ``observed_at`` stays
        NULL because no source timestamp can be recovered honestly.
        """
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(messages)").fetchall()
        }
        add_column_if_missing(
            self._conn,
            columns,
            "ingested_at",
            "ALTER TABLE messages ADD COLUMN ingested_at REAL",
        )
        add_column_if_missing(
            self._conn,
            columns,
            "observed_at",
            "ALTER TABLE messages ADD COLUMN observed_at REAL",
        )
        add_column_if_missing(
            self._conn,
            columns,
            "observed_at_source",
            "ALTER TABLE messages ADD COLUMN observed_at_source TEXT",
        )
        # ONE-TIME legacy backfill, gated by a done-marker. Without the marker
        # this UPDATE is a full-table scan on every boot (no index can serve
        # `ingested_at IS NULL` on a column that is NULL for zero rows), and on
        # 2026-09-22 it was the SECOND ~21-minute boot stall of the day after
        # the search_content backfill was fixed — same class, next line down.
        # New rows get ingested_at from the write path, so once the legacy rows
        # are filled there is nothing left for this statement to do, ever.
        if not is_migration_step_complete(self._conn, _INGESTED_AT_BACKFILL_STEP):
            self._conn.execute(
                "UPDATE messages SET ingested_at = timestamp WHERE ingested_at IS NULL"
            )
            mark_migration_step_complete(self._conn, _INGESTED_AT_BACKFILL_STEP)

    # -- Write operations ---------------------------------------------------

    @_open_conn
    def append(self, session_id: str, msg: Dict[str, Any],
               token_estimate: int = 0, source: str = "",
               conversation_id: str = "") -> int:
        """Persist a message and return its store_id."""
        msg = protect_message_for_ingest(
            msg,
            config=self._ingest_protection_config,
            hermes_home=self._hermes_home,
            session_id=session_id,
        )
        tool_calls = msg.get("tool_calls")
        tc_json = json.dumps(tool_calls) if tool_calls else None
        content_plain = _normalize_content_value(msg.get("content"))
        search_content = _index_safe_text(msg.get("content"), self._ingest_protection_config)
        content_plain, search_content, tc_json = _mask_row_values(
            self._ingest_protection_config, content_plain, search_content, tc_json
        )
        content_stored = _encrypted_or_plain(self._cipher, content_plain, field="content")
        tool_calls_stored = _encrypted_or_plain(self._cipher, tc_json, field="tool_calls")
        observed_at = _normalize_observed_at(msg.get("timestamp"))
        ingested_at = time.time()

        with self._write_lock:
            cur = self._conn.execute(
                """INSERT INTO messages
                   (session_id, source, conversation_id, role, content, search_content, tool_call_id, tool_calls,
                    tool_name, timestamp, token_estimate, pinned, ingested_at,
                    observed_at, observed_at_source)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    _normalize_source_value(source),
                    _normalize_conversation_id_value(conversation_id),
                    msg.get("role", "unknown"),
                    content_stored,
                    search_content,
                    msg.get("tool_call_id"),
                    tool_calls_stored,
                    msg.get("tool_name"),
                    ingested_at,
                    token_estimate,
                    0,
                    ingested_at,
                    observed_at,
                    "host_message_timestamp" if observed_at is not None else None,
                ),
            )
            self._conn.commit()
            ensure_lcm_file_permissions(self.db_path)
            return cur.lastrowid

    def append_batch(self, session_id: str,
                     messages: List[Dict[str, Any]],
                     token_estimates: List[int] | None = None,
                     source: str = "",
                     conversation_id: str = "") -> List[int]:
        """Persist multiple messages in one transaction. Returns store_ids."""
        protected_messages = protect_messages_for_ingest(
            messages,
            config=self._ingest_protection_config,
            hermes_home=self._hermes_home,
            session_id=session_id,
        )
        return self._append_protected_batch(
            session_id,
            protected_messages,
            token_estimates,
            source=source,
            conversation_id=conversation_id,
        )

    @_open_conn
    def _append_protected_batch(self, session_id: str,
                                messages: List[Dict[str, Any]],
                                token_estimates: List[int] | None = None,
                                source: str = "",
                                conversation_id: str = "",
                                replay_digests: List[str | None] | None = None) -> List[int]:
        """Persist messages that already passed ingest protection.

        This is an internal fast path for callers that need the protected form
        before storage, for example to update active replay with raw-payload
        stubs. Direct callers should use ``append_batch`` so storage-boundary
        payload protection cannot be bypassed accidentally.
        """
        if token_estimates is None:
            token_estimates = [0] * len(messages)
        if replay_digests is None:
            replay_digests = [None] * len(messages)

        ids = []
        with self._write_lock, self._conn:
            for msg, est, raw_digest in zip(messages, token_estimates, replay_digests):
                tc = msg.get("tool_calls")
                tc_json = json.dumps(tc) if tc else None
                content_plain = _normalize_content_value(msg.get("content"))
                search_content = _index_safe_text(msg.get("content"), self._ingest_protection_config)
                raw_values = (content_plain, search_content, tc_json)
                content_plain, search_content, tc_json = _mask_row_values(
                    self._ingest_protection_config, content_plain, search_content, tc_json
                )
                replay_digest = _kept_replay_digest(
                    self._ingest_protection_config, raw_digest, raw_values, (content_plain, search_content, tc_json)
                )
                content_stored = _encrypted_or_plain(self._cipher, content_plain, field="content")
                tool_calls_stored = _encrypted_or_plain(self._cipher, tc_json, field="tool_calls")
                # Timestamp contract (fork-preserving + upstream columns):
                #   `timestamp`   = per-row REAL time. A replayed row carries its
                #                   original arrival time; _coerce_ts preserves it
                #                   (a genuinely-new row with no usable timestamp
                #                   falls back to now). This is the fork contract
                #                   asserted by test_ingest_timestamp_fidelity
                #                   (the timestamp-collapse regression: a replay
                #                   batch must NOT re-stamp every row with one
                #                   time.time() instant).
                #   `ingested_at` = when THIS process wrote the row (always now).
                #   `observed_at` = upstream's separate host-arrival column, kept
                #                   for parity; NULL when the row carried no time.
                # An earlier merge set row_ts = time.time() for every row and
                # moved arrival time to observed_at only — which collapsed the
                # per-row `timestamp` the fork test reads. Restored.
                ts = time.time()
                row_ts = _coerce_ts(msg.get("timestamp"))
                observed_at = _normalize_observed_at(msg.get("timestamp"))
                cur = self._conn.execute(
                    """INSERT INTO messages
                       (session_id, source, conversation_id, role, content, search_content, tool_call_id, tool_calls,
                        tool_name, timestamp, token_estimate, pinned, ingested_at,
                        observed_at, observed_at_source)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        session_id,
                        _normalize_source_value(source),
                        _normalize_conversation_id_value(conversation_id),
                        msg.get("role", "unknown"),
                        content_stored,
                        search_content,
                        msg.get("tool_call_id"),
                        tool_calls_stored,
                        msg.get("tool_name"),
                        row_ts,
                        est,
                        0,
                        ts,
                        observed_at,
                        "host_message_timestamp" if observed_at is not None else None,
                    ),
                )
                if replay_digest is not None:
                    self._conn.execute(
                        "UPDATE messages SET replay_digest = ? WHERE store_id = ?", (replay_digest, cur.lastrowid)
                    )
                ids.append(cur.lastrowid)
        ensure_lcm_file_permissions(self.db_path)
        return ids

    @_open_conn
    def reassign_session_messages(self, old_session_id: str, new_session_id: str) -> int:
        """Move all persisted messages from one session_id to another."""
        if not old_session_id or not new_session_id or old_session_id == new_session_id:
            return 0
        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE messages SET session_id = ? WHERE session_id = ?",
                (new_session_id, old_session_id),
            )
            self._conn.commit()
            return cur.rowcount if cur.rowcount is not None else 0

    @_open_conn
    def delete_session_messages(self, session_id: str) -> int:
        """Delete all messages for a session. Returns count deleted."""
        with self._write_lock:
            cur = self._conn.execute(
                "DELETE FROM messages WHERE session_id = ?",
                (session_id,),
            )
            self._conn.commit()
            deleted = cur.rowcount if cur.rowcount is not None else 0
            return deleted

    @_open_conn
    def gc_externalized_tool_result(
        self,
        store_id: int,
        placeholder: str,
        *,
        before_commit: "Callable[[sqlite3.Connection, int], None] | None" = None,
    ) -> bool:
        """Rewrite one unpinned tool-result row to a compact GC placeholder.

        When ``before_commit`` is given it runs on this store's connection AFTER
        the content rewrite and BEFORE the single commit, so a caller can archive
        the row's now-stale chunks in the SAME transaction as the rewrite. Without
        that atomicity a recall landing between the content-rewrite commit and a
        later batch archive would slice the new (short) content at the old chunk
        offsets, returning a garbled fragment (F2).
        """
        with self._write_lock:
            row = self._conn.execute(
                "SELECT role, pinned, content, tool_call_id FROM messages WHERE store_id = ?",
                (store_id,),
            ).fetchone()
            if row is None:
                return False
            role, pinned, current_content, tool_call_id = row
            try:
                current_plain = self._cipher.decrypt_text(current_content, field="content")
            except RuntimeError:
                current_plain = current_content
            if role != "tool" or bool(pinned) or current_plain == placeholder:
                return False
            placeholder_tokens = count_message_tokens(
                {
                    "role": "tool",
                    "content": placeholder,
                    "tool_call_id": tool_call_id,
                }
            )
            self._conn.execute(
                "UPDATE messages SET content = ?, search_content = ?, token_estimate = ? WHERE store_id = ?",
                (
                    _encrypted_or_plain(self._cipher, placeholder, field="content"),
                    _index_safe_text(placeholder, self._ingest_protection_config),
                    placeholder_tokens,
                    store_id,
                ),
            )
            if before_commit is not None:
                before_commit(self._conn, store_id)
            self._conn.commit()
            ensure_lcm_file_permissions(self.db_path)
            return True

    @_open_conn
    def pin(self, store_id: int) -> None:

        """Mark a message as pinned (protected from pruning)."""
        with self._write_lock:
            self._conn.execute(
                "UPDATE messages SET pinned = 1 WHERE store_id = ?", (store_id,)
            )
            self._conn.commit()

    @_open_conn
    def unpin(self, store_id: int) -> None:
        with self._write_lock:
            self._conn.execute(
                "UPDATE messages SET pinned = 0 WHERE store_id = ?", (store_id,)
            )
            self._conn.commit()

    # -- Read operations ----------------------------------------------------

    @_open_conn
    def get(self, store_id: int) -> Optional[Dict[str, Any]]:
        """Retrieve a single message by store_id."""
        row = self._conn.execute(
            f"SELECT {_MESSAGE_SELECT_COLUMNS} FROM messages WHERE store_id = ?", (store_id,)
        ).fetchone()
        return self._row_to_dict(row) if row else None

    @_open_conn
    def get_batch(self, store_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        """Retrieve multiple messages by store_id in a single query.

        Returns a dict mapping store_id → message dict.
        """
        if not store_ids:
            return {}
        placeholders = ",".join("?" for _ in store_ids)
        rows = self._conn.execute(
            f"SELECT {_MESSAGE_SELECT_COLUMNS} FROM messages WHERE store_id IN ({placeholders})",
            store_ids,
        ).fetchall()
        return {row[0]: self._row_to_dict(row) for row in rows}

    @_open_conn
    def scan_evidence_rows(self, *, limit: int = 4096) -> Dict[str, Any]:
        """Return one bounded, read-only whole-corpus evidence snapshot.

        The window metadata and rows come from one SQLite statement, so a
        caller cannot accidentally certify finite coverage from a count and a
        row page taken at different corpus generations.  This API deliberately
        has no query or session filter: a narrower scan is not whole-corpus
        coverage.  Callers must treat ``truncated`` as an honest fallback.
        """
        bounded_limit = min(4096, max(1, int(limit)))
        rows = self._conn.execute(
            f"""
            WITH snapshot AS (
                SELECT {_MESSAGE_SELECT_COLUMNS},
                       COUNT(*) OVER () AS snapshot_total_rows,
                       MAX(store_id) OVER () AS snapshot_max_store_id,
                       SUM(CASE WHEN observed_at IS NULL THEN 1 ELSE 0 END)
                           OVER () AS snapshot_observed_at_missing_rows
                FROM messages
            )
            SELECT * FROM snapshot
            ORDER BY store_id
            LIMIT ?
            """,
            (bounded_limit,),
        ).fetchall()
        if not rows:
            return {
                "rows": [],
                "snapshot_max_store_id": 0,
                "total_rows": 0,
                "returned_rows": 0,
                "truncated": False,
                "observed_at_missing_rows": 0,
            }
        message_column_count = _MESSAGE_SELECT_COLUMN_COUNT
        total_rows = int(rows[0][message_column_count] or 0)
        snapshot_max_store_id = int(rows[0][message_column_count + 1] or 0)
        observed_at_missing_rows = int(rows[0][message_column_count + 2] or 0)
        messages = [self._row_to_dict(row[:message_column_count]) for row in rows]
        return {
            "rows": messages,
            "snapshot_max_store_id": snapshot_max_store_id,
            "total_rows": total_rows,
            "returned_rows": len(messages),
            "truncated": total_rows > len(messages),
            "observed_at_missing_rows": observed_at_missing_rows,
        }

    @_open_conn
    def get_range(self, session_id: str, start_id: int = 0,
                  end_id: int | None = None,
                  limit: int = 1000,
                  conversation_id: str | None = None) -> List[Dict[str, Any]]:
        """Get messages in a store_id range for a session."""
        where = ["session_id = ?", "store_id >= ?", _VISIBLE_MESSAGE_CLAUSE]
        args: list[Any] = [session_id, start_id]
        conversation_clause, conversation_args = _conversation_filter_clause("conversation_id", conversation_id)
        if conversation_clause:
            where.append(conversation_clause)
            args.extend(conversation_args)
        if end_id is not None:
            where.append("store_id <= ?")
            args.append(end_id)
        args.append(limit)
        rows = self._conn.execute(
            f"""SELECT {_MESSAGE_SELECT_COLUMNS} FROM messages
               WHERE {' AND '.join(where)}
               ORDER BY store_id LIMIT ?""",
            args,
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def _session_load_where(
        self,
        session_id: str,
        *,
        roles: list[str] | None = None,
        time_from: float | None = None,
        time_to: float | None = None,
    ) -> tuple[list[str], list[Any]]:
        where = ["session_id = ?", _VISIBLE_MESSAGE_CLAUSE]
        args: list[Any] = [session_id]
        if roles:
            placeholders = ",".join("?" for _ in roles)
            where.append(f"role IN ({placeholders})")
            args.extend(roles)
        if time_from is not None:
            where.append("timestamp >= ?")
            args.append(time_from)
        if time_to is not None:
            where.append("timestamp <= ?")
            args.append(time_to)
        return where, args

    @_open_conn
    def count_session_load_messages(
        self,
        session_id: str,
        *,
        roles: list[str] | None = None,
        time_from: float | None = None,
        time_to: float | None = None,
    ) -> int:
        """Count messages matching the lcm_load_session filter contract."""
        where, args = self._session_load_where(
            session_id,
            roles=roles,
            time_from=time_from,
            time_to=time_to,
        )
        return int(
            self._conn.execute(
                f"SELECT COUNT(*) FROM messages WHERE {' AND '.join(where)}",
                args,
            ).fetchone()[0]
        )

    @_open_conn
    def load_session_page(
        self,
        session_id: str,
        *,
        after_store_id: int = 0,
        limit: int = 100,
        roles: list[str] | None = None,
        time_from: float | None = None,
        time_to: float | None = None,
    ) -> List[Dict[str, Any]]:
        """Load one ordered raw-message page for a session.

        ``after_store_id`` is exclusive so callers can use the previous page's
        ``next_cursor`` without duplicating the cursor row.
        """
        where, args = self._session_load_where(
            session_id,
            roles=roles,
            time_from=time_from,
            time_to=time_to,
        )
        where.append("store_id > ?")
        args.extend([after_store_id, limit])
        rows = self._conn.execute(
            f"""SELECT {_MESSAGE_SELECT_COLUMNS} FROM messages
               WHERE {' AND '.join(where)}
               ORDER BY store_id LIMIT ?""",
            args,
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    @_open_conn
    def load_session_window(
        self,
        session_id: str,
        *,
        anchor_store_id: int,
        before: int = 2,
        after: int = 3,
        source: str | None = None,
        conversation_id: str | None = None,
        role: str | None = None,
        time_from: float | None = None,
        time_to: float | None = None,
    ) -> List[Dict[str, Any]]:
        """Load one bounded ordered window around an exact message anchor.

        The optional filters are the ones ``search`` / ``search_any`` apply, with the same clauses, so a window
        built for an lcm_grep hit never carries a row the call's filters exclude (t_0bfb2615).
        """
        before = min(12, max(0, int(before)))
        after = min(12, max(0, int(after)))
        extra: List[str] = []
        extra_args: List[Any] = []
        source_clause, source_args = _source_filter_clause("source", source)
        if source_clause:
            extra.append(source_clause)
            extra_args.extend(source_args)
        conversation_clause, conversation_args = _conversation_filter_clause("conversation_id", conversation_id)
        if conversation_clause:
            extra.append(conversation_clause)
            extra_args.extend(conversation_args)
        if role is not None:
            extra.append("role = ?")
            extra_args.append(role)
        if time_from is not None:
            extra.append("timestamp >= ?")
            extra_args.append(time_from)
        if time_to is not None:
            extra.append("timestamp <= ?")
            extra_args.append(time_to)
        filters = "".join(f" AND {clause}" for clause in extra)
        prior = self._conn.execute(
            f"""SELECT {_MESSAGE_SELECT_COLUMNS}
                FROM messages
                WHERE session_id = ? AND store_id < ? AND {_VISIBLE_MESSAGE_CLAUSE}{filters}
                ORDER BY store_id DESC LIMIT ?""",
            (session_id, anchor_store_id, *extra_args, before),
        ).fetchall()
        following = self._conn.execute(
            f"""SELECT {_MESSAGE_SELECT_COLUMNS}
                FROM messages
                WHERE session_id = ? AND store_id >= ? AND {_VISIBLE_MESSAGE_CLAUSE}{filters}
                ORDER BY store_id LIMIT ?""",
            (session_id, anchor_store_id, *extra_args, after + 1),
        ).fetchall()
        rows = list(reversed(prior)) + list(following)
        return [self._row_to_dict(row) for row in rows]

    @_open_conn
    def get_session_messages(self, session_id: str,
                             limit: int = 10000) -> List[Dict[str, Any]]:
        """Get all messages for a session, ordered by store_id."""
        rows = self._conn.execute(
            f"""SELECT {_MESSAGE_SELECT_COLUMNS} FROM messages
               WHERE session_id = ? AND {_VISIBLE_MESSAGE_CLAUSE}
               ORDER BY store_id LIMIT ?""",
            (session_id, limit),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    @_open_conn
    def get_session_messages_after(self, session_id: str,
                                   after_store_id: int = 0,
                                   limit: int = 10000) -> List[Dict[str, Any]]:
        """Get session messages after a store_id, ordered by store_id."""
        rows = self._conn.execute(
            f"""SELECT {_MESSAGE_SELECT_COLUMNS} FROM messages
               WHERE session_id = ? AND store_id > ? AND {_VISIBLE_MESSAGE_CLAUSE}
               ORDER BY store_id LIMIT ?""",
            (session_id, after_store_id, limit),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    @_open_conn
    def get_session_tail(self, session_id: str, limit: int = 1000) -> List[Dict[str, Any]]:
        """Get the latest messages for a session, returned in store order."""
        if limit <= 0:
            return []
        rows = self._conn.execute(
            f"""SELECT {_MESSAGE_SELECT_COLUMNS}
               FROM (
                   SELECT {_MESSAGE_SELECT_COLUMNS}
                   FROM messages
                   WHERE session_id = ? AND {_VISIBLE_MESSAGE_CLAUSE}
                   ORDER BY store_id DESC
                   LIMIT ?
               )
               ORDER BY store_id""",
            (session_id, limit),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    @_open_conn
    def get_session_count(self, session_id: str) -> int:
        """Count visible (non-superseded) messages in a session."""
        row = self._conn.execute(
            f"SELECT COUNT(*) FROM messages WHERE session_id = ? AND {_VISIBLE_MESSAGE_CLAUSE}",
            (session_id,),
        ).fetchone()
        return row[0] if row else 0

    @_open_conn
    def get_session_token_total(self, session_id: str) -> int:
        """Sum of token estimates for a session's visible messages."""
        row = self._conn.execute(
            f"SELECT COALESCE(SUM(token_estimate), 0) FROM messages WHERE session_id = ? AND {_VISIBLE_MESSAGE_CLAUSE}",
            (session_id,),
        ).fetchone()
        return row[0] if row else 0

    @_open_conn
    def get_source_stats(self, session_id: str | None = None) -> Dict[str, int]:
        """Return raw source-bucket counts for diagnostics."""
        where = ""
        args: list[Any] = []
        if session_id is not None:
            where = "WHERE session_id = ?"
            args.append(session_id)

        legacy_blank_clause = _legacy_blank_source_clause("source")
        query = f"""
            SELECT COUNT(*) AS messages_total,
                   COALESCE(SUM(CASE WHEN source = ? THEN 1 ELSE 0 END), 0) AS normalized_unknown_messages,
                   COALESCE(SUM(CASE WHEN {legacy_blank_clause} THEN 1 ELSE 0 END), 0) AS legacy_blank_source_messages,
                   COALESCE(SUM(CASE WHEN NOT {legacy_blank_clause} AND source != ? THEN 1 ELSE 0 END), 0) AS attributed_messages
            FROM messages
            {where}
            """
        query_args: list[Any] = [_UNKNOWN_SOURCE, _UNKNOWN_SOURCE, *args]
        row = self._conn.execute(query, query_args).fetchone()

        messages_total = int(row[0] or 0) if row else 0
        normalized_unknown = int(row[1] or 0) if row else 0
        legacy_blank = int(row[2] or 0) if row else 0
        attributed = int(row[3] or 0) if row else 0
        return {
            "messages_total": messages_total,
            "attributed_messages": attributed,
            "normalized_unknown_messages": normalized_unknown,
            "legacy_blank_source_messages": legacy_blank,
            "effective_unknown_messages": normalized_unknown + legacy_blank,
        }

    @_open_conn
    def scan_session_cleanup_stats(self) -> List[tuple]:
        """Per-session ``(session_id, message_count, token_total, node_count)``
        rows across messages and summary nodes, for ``/lcm doctor clean``
        candidate scanning. Callers own the pattern/protection policy."""
        return self._conn.execute(
            """
            WITH session_ids AS (
                SELECT session_id FROM messages
                UNION
                SELECT session_id FROM summary_nodes
            ),
            message_stats AS (
                SELECT session_id,
                       COUNT(*) AS message_count,
                       COALESCE(SUM(token_estimate), 0) AS token_total
                FROM messages
                GROUP BY session_id
            ),
            node_stats AS (
                SELECT session_id, COUNT(*) AS node_count
                FROM summary_nodes
                GROUP BY session_id
            )
            SELECT s.session_id,
                   COALESCE(m.message_count, 0) AS message_count,
                   COALESCE(m.token_total, 0) AS token_total,
                   COALESCE(n.node_count, 0) AS node_count
            FROM session_ids s
            LEFT JOIN message_stats m ON m.session_id = s.session_id
            LEFT JOIN node_stats n ON n.session_id = s.session_id
            ORDER BY s.session_id
            """
        ).fetchall()

    @_open_conn
    def scan_session_retention_stats(self, session_id: str) -> List[tuple]:
        """Per-session activity/token stats for one session (messages + summary
        nodes), for ``/lcm doctor retention`` scanning. Callers own the
        staleness/protection policy."""
        return self._conn.execute(
            """
            WITH session_ids AS (
                SELECT session_id FROM messages
                UNION
                SELECT session_id FROM summary_nodes
            ),
            message_stats AS (
                SELECT session_id,
                       COUNT(*) AS message_count,
                       COALESCE(SUM(token_estimate), 0) AS token_total,
                       MIN(timestamp) AS first_message_at,
                       MAX(timestamp) AS last_message_at
                FROM messages
                GROUP BY session_id
            ),
            node_stats AS (
                SELECT session_id,
                       COUNT(*) AS node_count,
                       COALESCE(SUM(token_count), 0) AS node_token_total,
                       MIN(COALESCE(earliest_at, created_at)) AS first_node_at,
                       MAX(COALESCE(latest_at, created_at)) AS last_node_at
                FROM summary_nodes
                GROUP BY session_id
            )
            SELECT s.session_id,
                   COALESCE(m.message_count, 0) AS message_count,
                   COALESCE(m.token_total, 0) AS token_total,
                   COALESCE(n.node_count, 0) AS node_count,
                   COALESCE(n.node_token_total, 0) AS node_token_total,
                   m.first_message_at,
                   m.last_message_at,
                   n.first_node_at,
                   n.last_node_at
            FROM session_ids s
            LEFT JOIN message_stats m ON m.session_id = s.session_id
            LEFT JOIN node_stats n ON n.session_id = s.session_id
            WHERE s.session_id = ?
            ORDER BY s.session_id
            """,
            (session_id,),
        ).fetchall()

    @_open_conn
    def get_source_normalization_plan(self) -> Dict[str, Any]:
        """Return a dry-run plan for normalizing legacy blank source values."""
        stats_before = self.get_source_stats()
        blank_clause = _legacy_blank_source_clause("source")
        row = self._conn.execute(
            f"""
            SELECT COUNT(*) AS would_update_messages,
                   COUNT(DISTINCT session_id) AS affected_sessions
            FROM messages
            WHERE {blank_clause}
            """
        ).fetchone()
        would_update = int(row[0] or 0) if row else 0
        affected_sessions = int(row[1] or 0) if row else 0
        return {
            "target_source": _UNKNOWN_SOURCE,
            "would_update_messages": would_update,
            "affected_sessions": affected_sessions,
            "stats_before": stats_before,
        }

    @_open_conn
    def normalize_legacy_blank_sources(self) -> Dict[str, Any]:
        """Normalize legacy NULL/blank source rows to the explicit unknown bucket."""
        stats_before = self.get_source_stats()
        blank_clause = _legacy_blank_source_clause("source")
        with self._write_lock, self._conn:
            cur = self._conn.execute(
                f"UPDATE messages SET source = ? WHERE {blank_clause}",
                (_UNKNOWN_SOURCE,),
            )
        updated = cur.rowcount if cur.rowcount is not None else 0
        stats_after = self.get_source_stats()
        return {
            "target_source": _UNKNOWN_SOURCE,
            "updated_messages": int(updated),
            "stats_before": stats_before,
            "stats_after": stats_after,
        }

    @_open_conn
    def get_time_bounds(self, store_ids: List[int]) -> tuple[float | None, float | None]:
        if not store_ids:
            return None, None
        placeholders = ",".join("?" * len(store_ids))
        row = self._conn.execute(
            f"SELECT MIN(timestamp), MAX(timestamp) FROM messages WHERE store_id IN ({placeholders})",
            store_ids,
        ).fetchone()
        if not row:
            return None, None
        return row[0], row[1]

    # -- Metadata key/value JSON --------------------------------------------

    def read_metadata_json(self, key: str) -> Any:
        """Return the JSON-decoded value stored under ``key`` in the metadata table.

        Returns ``None`` when the connection is closed, the key is absent, or the
        stored value is empty. JSON decoding is deliberately *not* wrapped: a
        malformed value raises, so callers keep the ``try``/``except`` scoping
        that decides whether one bad key aborts a multi-key load or is skipped.
        The read runs under ``_write_lock`` so ``close()`` cannot free the connection under it.
        """
        with self._write_lock:
            conn = self._conn
            if conn is None:
                return None
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = ?",
                (key,),
            ).fetchone()
        if not row or not row[0]:
            return None
        return json.loads(str(row[0]))

    def write_metadata_json(
        self,
        keys: list[str],
        serialized: str,
        *,
        skip_unchanged: bool = False,
    ) -> bool:
        """Write the pre-serialized JSON string ``serialized`` to every key in ``keys``.

        Serialization stays with the caller so it keeps control of ``sort_keys``
        and payload shape. Runs under the store write lock and issues at most one
        commit. With ``skip_unchanged=True`` a key already holding ``serialized``
        is left untouched and the commit is skipped entirely when nothing changed
        -- the ingest-hot-path optimization used by the placeholder count/ordinal
        writers. Returns ``True`` if any key was written.
        """
        wrote = False
        with self._write_lock:
            conn = self._conn
            if conn is None:
                return False
            for key in keys:
                if skip_unchanged:
                    existing = conn.execute(
                        "SELECT value FROM metadata WHERE key = ?", (key,)
                    ).fetchone()
                    if existing is not None and existing[0] == serialized:
                        continue
                conn.execute(
                    """
                    INSERT INTO metadata(key, value)
                    VALUES(?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, serialized),
                )
                wrote = True
            if wrote:
                conn.commit()
        return wrote

    # -- Compaction telemetry ------------------------------------------------

    @staticmethod
    def _compaction_telemetry_key(conversation_id: str) -> str:
        return f"compaction_telemetry:{conversation_id}"

    def read_compaction_telemetry(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        """Return the persisted per-conversation compaction-telemetry record, or None.

        Best-effort: a closed connection, missing/empty row, or malformed JSON all
        yield None. Telemetry is diagnostic and must never block a turn. Reads are
        unlocked, matching the store's other read paths.
        """
        if not conversation_id:
            return None
        try:
            data = self.read_metadata_json(self._compaction_telemetry_key(conversation_id))
        except (ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    def write_compaction_telemetry(self, conversation_id: str, record: Dict[str, Any]) -> None:
        """Upsert the per-conversation compaction-telemetry record.

        Stored as a single JSON row in the existing metadata table (no dedicated
        schema, no version bump) under the store write lock. The write -- and its
        commit -- is skipped when the serialized payload is unchanged so idle
        turns do not churn the row.
        """
        if not conversation_id:
            return
        serialized = json.dumps(record, sort_keys=True)
        key = self._compaction_telemetry_key(conversation_id)
        self.write_metadata_json([key], serialized, skip_unchanged=True)

    # -- Search -------------------------------------------------------------

    @_open_conn
    def _message_fts_flagged(self) -> bool:
        """True while a background scan's integrity-failed flag is set for
        ``messages_fts``. Read-only; no metadata table means no flag."""
        from .db_bootstrap import _integrity_failed_key

        try:
            row = self._conn.execute(
                "SELECT value FROM metadata WHERE key = ?",
                (_integrity_failed_key(build_message_fts_spec()),),
            ).fetchone()
        except sqlite3.Error:
            return False
        return bool(row and row[0])

    @_open_conn
    def search(self, query: str, session_id: str | None = None,
               limit: int = 20, sort: str | None = None,
               source: str | None = None,
               conversation_id: str | None = None,
               role: str | None = None,
               time_from: float | None = None,
               time_to: float | None = None,
               allow_operators: bool = False) -> List[Dict[str, Any]]:
        """FTS5 search across raw messages.

        Retrieval contract:
        - ``session_id`` limits which sessions are eligible
        - ``session_id=None`` means all sessions; an empty string is treated as
          a literal session id
        - ``source`` limits which raw rows inside those sessions are eligible
        - ``source='unknown'`` means the explicit unknown-source bucket, with
          legacy blank-source rows treated as equivalent for back-compat
        - ``conversation_id`` limits rows to one gateway conversation/session key
        - ``allow_operators`` marks a query the CALLER composed as FTS5 syntax,
          keeping its bare AND/OR/NOT/NEAR. Never set it for user or agent text
        """
        safe_query = sanitize_fts5_query(query, allow_operators=allow_operators)
        terms = extract_search_terms(safe_query)
        phrases = extract_quoted_phrases(safe_query)
        # LIKE is the fallback for text sanitization LOSES (CJK/emoji) and for a
        # query with no term left after it. A raw natural-language question is
        # NOT one of those: it sanitizes to a term form the index answers, so it
        # stays on the FTS path (F31 §3).
        # A background scan that flagged the index (row-count parity, structure
        # or deep integrity) means FTS MATCH can silently omit stored rows
        # until `/lcm doctor repair`. Fail CLOSED to the exhaustive LIKE path
        # while the flag stands (C6, #966).
        if requires_like_fallback(query, safe_query) or self._message_fts_flagged():
            return self._search_like(
                query,
                session_id=session_id,
                limit=limit,
                sort=sort,
                source=source,
                conversation_id=conversation_id,
                role=role,
                time_from=time_from,
                time_to=time_to,
            )

        order_by = _build_search_order_by(
            sort,
            "m.timestamp",
            _MESSAGE_ROLE_BIAS_SQL,
        )
        fetch_limit = compute_search_fetch_limit(limit, terms, phrases)
        candidate_cap = compute_search_candidate_cap(limit)
        apply_directness_adjustment = should_apply_directness_rank_adjustment(terms, phrases)
        max_rank_bonus = compute_directness_rank_bonus_upper_bound(terms, phrases) * 3e-7
        source_clause, source_args = _source_filter_clause("m.source", source)
        conversation_clause, conversation_args = _conversation_filter_clause("m.conversation_id", conversation_id)
        offset = 0
        scanned_rows = 0
        results: list[Dict[str, Any]] = []
        while True:
            try:
                where = ["messages_fts MATCH ?"]
                args: list[Any] = [safe_query]
                # Exclude replay-dedup soft-hidden rows so a re-ingested copy
                # never resurfaces as a duplicate search hit (v5 column).
                where.append("m.superseded_by IS NULL")
                if session_id is not None:
                    where.append("m.session_id = ?")
                    args.append(session_id)
                if source_clause:
                    where.append(source_clause)
                    args.extend(source_args)
                if conversation_clause:
                    where.append(conversation_clause)
                    args.extend(conversation_args)
                if role is not None:
                    where.append("m.role = ?")
                    args.append(role)
                if time_from is not None:
                    where.append("m.timestamp >= ?")
                    args.append(time_from)
                if time_to is not None:
                    where.append("m.timestamp <= ?")
                    args.append(time_to)
                args.extend([fetch_limit, offset])
                rows = self._conn.execute(
                    f"""SELECT m.store_id, m.session_id, m.source, m.role, m.content, m.tool_call_id,
                              m.tool_calls, m.tool_name, m.timestamp, m.token_estimate, m.pinned, m.conversation_id,
                              m.ingested_at, m.observed_at, m.observed_at_source,
                              rank as search_rank,
                              snippet(messages_fts, 0, '>>>', '<<<', '...', 40) as snippet
                       FROM messages_fts fts
                       JOIN messages m ON m.store_id = fts.rowid
                       WHERE {' AND '.join(where)}
                       ORDER BY {order_by} LIMIT ? OFFSET ?""",
                    args,
                ).fetchall()
                scanned_rows += len(rows)
            except sqlite3.Error as exc:
                logger.warning("FTS message search failed, falling back to LIKE: %s", exc)
                return self._search_like(
                    query,
                    session_id=session_id,
                    limit=limit,
                    sort=sort,
                    source=source,
                    conversation_id=conversation_id,
                    role=role,
                    time_from=time_from,
                    time_to=time_to,
                )

            raw_primary_values: list[float] = []
            for r in rows:
                d = self._row_to_dict(r)
                base_columns = _MESSAGE_SELECT_COLUMN_COUNT
                d["search_rank"] = r[base_columns] if len(r) > base_columns else None
                d["snippet"] = r[base_columns + 1] if len(r) > (base_columns + 1) else ""
                d["_directness_score"] = _message_directness_score(d.get("role"), d.get("content"), terms, phrases)
                if apply_directness_adjustment and d["search_rank"] is not None:
                    rank_adjustment = max(float(d["_directness_score"]), 0.0)
                    d["search_rank"] = float(d["search_rank"]) - (rank_adjustment * 3e-7)
                raw_primary_values.append(_fts_primary_value(d, sort))
                results.append(d)
            results.sort(key=lambda result: _fts_result_sort_key(result, sort))

            if not apply_directness_adjustment or len(rows) < fetch_limit or len(results) <= limit:
                return results[:limit]

            worst_visible_primary = _fts_primary_value(results[min(limit, len(results)) - 1], sort)
            last_fetched_primary = raw_primary_values[-1]
            best_unseen_primary = last_fetched_primary - max_rank_bonus
            if best_unseen_primary > worst_visible_primary:
                return results[:limit]

            if scanned_rows >= candidate_cap:
                return results[:limit]

            offset += len(rows)
            remaining = candidate_cap - scanned_rows
            if remaining <= 0:
                return results[:limit]
            fetch_limit = min(fetch_limit * 2, remaining)

    @_open_conn
    def search_any(self, query: str, session_id: str | None = None,
                   limit: int = 20,
                   source: str | None = None,
                   conversation_id: str | None = None,
                   role: str | None = None,
                   time_from: float | None = None,
                   time_to: float | None = None) -> List[Dict[str, Any]]:
        """Any-term, bm25-ranked, bounded FTS5 search for natural-language text (lcm_grep ``match="any"``).

        Same filters and result shape as :meth:`search`. The query's rarest tokens (document frequency counted
        only up to ``ANY_TERM_DF_CAP``; at most ``ANY_TERM_PROBE_MAX`` tokens probed, longest first) are OR-ed and
        ranked by bm25; tokens at the cap are dropped. When every token is at the cap, the rows holding all of
        them are returned newest first, without bm25. ``snippet()`` runs only for the returned rows.
        Characters the index cannot spell (emoji) are dropped rather than sent to the unbounded LIKE scan; only a
        flagged index takes :meth:`_search_like`, the fail-closed rule :meth:`search` follows (C6).
        """
        from . import search_query as _sq

        tokens = _sq.any_term_tokens(query)
        if not tokens:
            return []
        if self._message_fts_flagged():
            return self._search_like(
                query, session_id=session_id, limit=limit, sort="relevance", source=source,
                conversation_id=conversation_id, role=role, time_from=time_from, time_to=time_to,
            )
        cap = int(_sq.ANY_TERM_DF_CAP)
        probe = sorted(tokens, key=lambda t: (-len(t), tokens.index(t)))[: int(_sq.ANY_TERM_PROBE_MAX)]
        df: dict[str, int] = {}
        for token in probe:
            df[token] = self._conn.execute(
                "SELECT count(*) FROM (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ? LIMIT ?)",
                (_sq.fts5_quote_token(token), cap),
            ).fetchone()[0]
        rare = sorted((t for t in probe if 0 < df[t] < cap), key=lambda t: (df[t], probe.index(t)))
        rare = rare[: int(_sq.ANY_TERM_MAX)]
        common: list[str] = []
        if rare:
            match_expr = " OR ".join(_sq.fts5_quote_token(t) for t in rare)
            order_by = f"rank ASC, {_MESSAGE_ROLE_BIAS_SQL} ASC, m.timestamp DESC"
            rank_sql = "rank"
        else:
            common = [t for t in probe if df[t] >= cap]
            if not common:
                return []
            match_expr = " AND ".join(_sq.fts5_quote_token(t) for t in common)
            order_by = "fts.rowid DESC"  # FTS5 walks the doclist newest-first and stops at LIMIT
            rank_sql = "NULL"
        where = ["messages_fts MATCH ?", "m.superseded_by IS NULL"]
        args: list[Any] = [match_expr]
        if session_id is not None:
            where.append("m.session_id = ?")
            args.append(session_id)
        source_clause, source_args = _source_filter_clause("m.source", source)
        if source_clause:
            where.append(source_clause)
            args.extend(source_args)
        conversation_clause, conversation_args = _conversation_filter_clause("m.conversation_id", conversation_id)
        if conversation_clause:
            where.append(conversation_clause)
            args.extend(conversation_args)
        if role is not None:
            where.append("m.role = ?")
            args.append(role)
        if time_from is not None:
            where.append("m.timestamp >= ?")
            args.append(time_from)
        if time_to is not None:
            where.append("m.timestamp <= ?")
            args.append(time_to)
        args.append(max(1, int(limit)))
        rows = self._conn.execute(
            f"""SELECT m.store_id, m.session_id, m.source, m.role, m.content, m.tool_call_id,
                      m.tool_calls, m.tool_name, m.timestamp, m.token_estimate, m.pinned, m.conversation_id,
                      m.ingested_at, m.observed_at, m.observed_at_source,
                      {rank_sql} as search_rank
               FROM messages_fts fts
               JOIN messages m ON m.store_id = fts.rowid
               WHERE {' AND '.join(where)}
               ORDER BY {order_by} LIMIT ?""",
            args,
        ).fetchall()
        if not rows:
            return []
        ids = [r[0] for r in rows]
        snippets = dict(self._conn.execute(
            f"""SELECT rowid, snippet(messages_fts, 0, '>>>', '<<<', '...', 40) FROM messages_fts
                WHERE messages_fts MATCH ? AND rowid IN ({','.join('?' * len(ids))})""",
            [match_expr, *ids],
        ).fetchall())
        terms = rare or common
        results: list[Dict[str, Any]] = []
        for r in rows:
            d = self._row_to_dict(r)
            d["search_rank"] = r[_MESSAGE_SELECT_COLUMN_COUNT]
            d["snippet"] = snippets.get(d["store_id"], "")
            d["_directness_score"] = _message_directness_score(d.get("role"), d.get("content"), terms)
            results.append(d)
        return results

    @_open_conn
    def _search_like(self, query: str, session_id: str | None = None,
                     limit: int = 20, sort: str | None = None,
                     source: str | None = None,
                     conversation_id: str | None = None,
                     role: str | None = None,
                     time_from: float | None = None,
                     time_to: float | None = None) -> List[Dict[str, Any]]:
        # LIKE keeps every character the index cannot spell (emoji, punctuation)
        # because substring matching is the only way to find those rows.
        safe_query = sanitize_like_query(query)
        terms = extract_search_terms(safe_query)
        phrases = extract_quoted_phrases(safe_query)
        if not terms:
            return []
        fetch_limit = compute_search_fetch_limit(limit, terms, phrases)

        where: list[str] = ["superseded_by IS NULL"]
        args: list[Any] = []
        if session_id is not None:
            where.append("session_id = ?")
            args.append(session_id)
        source_clause, source_args = _source_filter_clause("source", source)
        if source_clause:
            where.append(source_clause)
            args.extend(source_args)
        conversation_clause, conversation_args = _conversation_filter_clause("conversation_id", conversation_id)
        if conversation_clause:
            where.append(conversation_clause)
            args.extend(conversation_args)
        if role is not None:
            where.append("role = ?")
            args.append(role)
        if time_from is not None:
            where.append("timestamp >= ?")
            args.append(time_from)
        if time_to is not None:
            where.append("timestamp <= ?")
            args.append(time_to)
        like_clauses = []
        for term in terms:
            like_clauses.append("content LIKE ? ESCAPE '\\'")
            args.append(f"%{escape_like(term)}%")
        where.append("(" + " OR ".join(like_clauses) + ")")
        fetch_limit = compute_like_fallback_fetch_limit(limit, terms, phrases)
        base_args = list(args)
        normalized_sort = normalize_search_sort(sort)
        results: List[Dict[str, Any]] = []
        collapse_risky_repeats = contains_risky_fts_ascii(query)
        order_by = ""
        order_args: list[Any] = []
        role_bias = "CASE role WHEN 'user' THEN 0 WHEN 'assistant' THEN 1 WHEN 'tool' THEN 2 ELSE 1 END"

        def count_expr(term: str) -> tuple[str, list[Any]]:
            return (
                "((LENGTH(LOWER(content)) - LENGTH(REPLACE(LOWER(content), LOWER(?), ''))) "
                "/ NULLIF(LENGTH(?), 0))",
                [term, term],
            )

        if normalized_sort == "recency":
            role_bias = "CASE role WHEN 'user' THEN 0 WHEN 'assistant' THEN 1 WHEN 'tool' THEN 2 ELSE 1 END"

            # Fork: score against search_content (plaintext index column), NOT
            # content — with encryption enabled content is ciphertext.
            def count_expr(term: str) -> tuple[str, list[Any]]:
                return (
                    "((LENGTH(LOWER(content)) - LENGTH(REPLACE(LOWER(content), LOWER(?), ''))) "
                    "/ NULLIF(LENGTH(?), 0))",
                    [term, term],
                )

            score_exprs: list[str] = []
            for term in terms:
                if collapse_risky_repeats:
                    score_exprs.append("CASE WHEN content LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END")
                    order_args.append(f"%{escape_like(term)}%")
                else:
                    expr, expr_args = count_expr(term)
                    score_exprs.append(expr)
                    order_args.extend(expr_args)
            score_expr = " + ".join(score_exprs) if score_exprs else "0"

            def build_unique_exprs(selected_terms: list[str]) -> tuple[str, list[Any]]:
                parts: list[str] = []
                expr_args: list[Any] = []
                for selected_term in selected_terms:
                    expr, args_for_expr = count_expr(selected_term)
                    parts.append(f"CASE WHEN ({expr}) > 0 THEN 1 ELSE 0 END")
                    expr_args.extend(args_for_expr)
                return (" + ".join(parts) if parts else "0", expr_args)

            def build_total_exprs(selected_terms: list[str]) -> tuple[str, list[Any]]:
                parts: list[str] = []
                expr_args: list[Any] = []
                for selected_term in selected_terms:
                    expr, args_for_expr = count_expr(selected_term)
                    parts.append(expr)
                    expr_args.extend(args_for_expr)
                return (" + ".join(parts) if parts else "0", expr_args)

            directness_args: list[Any] = []
            unique_score_expr, expr_args = build_unique_exprs(terms)
            directness_args.extend(expr_args)
            normalized_phrases = {(phrase or "").strip().lower() for phrase in phrases if (phrase or "").strip()}
            if phrases:
                phrase_hit_exprs: list[str] = []
                for phrase in phrases:
                    phrase_hit_exprs.append("CASE WHEN INSTR(LOWER(content), LOWER(?)) > 0 THEN 1 ELSE 0 END")
                    directness_args.append(phrase)
                phrase_hit_expr = " + ".join(phrase_hit_exprs) if phrase_hit_exprs else "0"
                non_phrase_terms = [term for term in terms if term.strip().lower() not in normalized_phrases]
                non_phrase_total_expr, expr_args = build_total_exprs(non_phrase_terms)
                directness_args.extend(expr_args)
                non_phrase_unique_expr, expr_args = build_unique_exprs(non_phrase_terms)
                directness_args.extend(expr_args)
                repetition_expr = f"MAX(({non_phrase_total_expr}) - ({non_phrase_unique_expr}), 0)"
                directness_expr = f"(({unique_score_expr}) * 5.0) + (({phrase_hit_expr}) * 8.0) - MIN(({repetition_expr}), 6)"
            else:
                total_repetition_expr, expr_args = build_total_exprs(terms)
                directness_args.extend(expr_args)
                unique_repetition_expr, expr_args = build_unique_exprs(terms)
                directness_args.extend(expr_args)
                repetition_expr = f"MAX(({total_repetition_expr}) - ({unique_repetition_expr}), 0)"
                directness_expr = f"(({unique_score_expr}) * 5.0) - MIN(({repetition_expr}), 6)"
            order_args.extend(directness_args)
            order_by = (
                f"ORDER BY timestamp DESC, {role_bias} ASC, ({score_expr}) DESC, "
                f"({directness_expr}) DESC, store_id DESC"
            )

        def add_rows(rows: list[sqlite3.Row]) -> None:
            for row in rows:
                result = self._row_to_dict(row)
                # Score on the decrypted content (_row_to_dict already ran the
                # cipher), so this works for plain AND encrypted stores.
                content = result.get("content") or ""
                score = sum(
                    min(count_term_matches(content, term), 1) if collapse_risky_repeats else count_term_matches(content, term)
                    for term in terms
                )
                if score <= 0:
                    continue
                result["search_rank"] = -float(score)
                result["snippet"] = build_snippet(content, terms)
                result["_fallback_score"] = float(score)
                result["_directness_score"] = _message_directness_score(result.get("role"), content, terms, phrases)
                results.append(result)

        if normalized_sort == "recency":
            candidate_cap = compute_search_candidate_cap(limit)
            offset = 0
            scanned_rows = 0
            while True:
                batch_limit = min(fetch_limit, candidate_cap - scanned_rows)
                if batch_limit <= 0:
                    break
                rows = self._conn.execute(
                    f"""SELECT {_MESSAGE_SELECT_COLUMNS}, search_content
                        FROM messages
                        WHERE {' AND '.join(where)}
                        {order_by}
                        LIMIT ? OFFSET ?""",
                    [*base_args, *order_args, batch_limit, offset],
                ).fetchall()
                scanned_rows += len(rows)
                add_rows(rows)
                offset += len(rows)
                if len(rows) < batch_limit:
                    break
                if scanned_rows >= candidate_cap:
                    boundary_timestamp = rows[-1][8]
                    boundary_role_bias = _message_role_bias(rows[-1][3])
                    while True:
                        tie_rows = self._conn.execute(
                            f"""SELECT {_MESSAGE_SELECT_COLUMNS}, search_content
                                FROM messages
                                WHERE {' AND '.join(where)}
                                {order_by}
                                LIMIT ? OFFSET ?""",
                            [*base_args, *order_args, fetch_limit, offset],
                        ).fetchall()
                        if not tie_rows:
                            break
                        matching_tie_rows = []
                        reached_next_primary_group = False
                        for tie_row in tie_rows:
                            if tie_row[8] == boundary_timestamp and _message_role_bias(tie_row[3]) == boundary_role_bias:
                                matching_tie_rows.append(tie_row)
                            else:
                                reached_next_primary_group = True
                                break
                        add_rows(matching_tie_rows)
                        if reached_next_primary_group or len(tie_rows) < fetch_limit:
                            break
                        offset += len(tie_rows)
                    break
        else:
            # Deterministic relevance/hybrid candidate scan for LIKE fallback.
            # Apply the same coarse score/directness ordering before the hard
            # candidate cap that Python uses below; otherwise a recent-biased
            # window can exclude older but materially better relevance matches.
            # Fork: score against search_content (plaintext index), not content
            # (ciphertext under encryption).
            score_exprs: list[str] = []
            order_args = []
            for term in terms:
                if collapse_risky_repeats:
                    score_exprs.append("CASE WHEN content LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END")
                    order_args.append(f"%{escape_like(term)}%")
                else:
                    expr, expr_args = count_expr(term)
                    score_exprs.append(expr)
                    order_args.extend(expr_args)
            score_expr = " + ".join(score_exprs) if score_exprs else "0"
            exact_query = (query or "").strip()
            exact_expr = "CASE WHEN LOWER(content) = LOWER(?) THEN 1 ELSE 0 END" if exact_query else "0"
            exact_args: list[Any] = [exact_query] if exact_query else []
            directness_expr = "0.0 + 0"

            if normalized_sort == "hybrid":
                primary_expr = (
                    f"(({score_expr}) / (1 + (MAX(0.0, "
                    f"((strftime('%s','now') - timestamp) / 3600.0)) * {AGE_DECAY_RATE})))"
                )
            else:
                primary_expr = f"({score_expr})"

            order_by = (
                f"ORDER BY {primary_expr} DESC, ({exact_expr}) DESC, ({directness_expr}) DESC, "
                f"{role_bias} ASC, timestamp DESC, store_id DESC"
            )
            candidate_cap = compute_search_candidate_cap(limit)
            offset = 0
            while offset < candidate_cap:
                batch_limit = min(fetch_limit, candidate_cap - offset)
                rows = self._conn.execute(
                    f"""SELECT {_MESSAGE_SELECT_COLUMNS}
                        FROM messages
                        WHERE {' AND '.join(where)}
                        {order_by}
                        LIMIT ? OFFSET ?""",
                    [*base_args, *order_args, *exact_args, batch_limit, offset],
                ).fetchall()
                if not rows:
                    break
                add_rows(rows)
                offset += len(rows)
                if len(rows) < batch_limit:
                    break

        results.sort(key=lambda result: _fallback_result_sort_key(result, sort))
        for result in results:
            result.pop("_fallback_score", None)
        return results[:limit]

    # -- Helpers ------------------------------------------------------------

    def _row_to_dict(self, row) -> Dict[str, Any]:
        """Convert a sqlite3 row to a dict."""
        if row is None:
            return {}
        cols = [
            "store_id", "session_id", "source", "role", "content", "tool_call_id",
            "tool_calls", "tool_name", "timestamp", "token_estimate", "pinned", "conversation_id",
            "ingested_at", "observed_at", "observed_at_source",
        ]
        d = dict(zip(cols, row[:len(cols)]))
        d["source"] = _normalize_source_value(d.get("source"))
        d["content"] = self._cipher.decrypt_text(d.get("content"), field="content")
        d["tool_calls"] = self._cipher.decrypt_text(d.get("tool_calls"), field="tool_calls")
        d["conversation_id"] = _normalize_conversation_id_value(d.get("conversation_id"))
        # Deserialize tool_calls JSON
        tool_calls_value = d.get("tool_calls")
        if isinstance(tool_calls_value, str) and tool_calls_value:
            try:
                d["tool_calls"] = json.loads(tool_calls_value)
            except (json.JSONDecodeError, TypeError):
                pass
        return d

    def to_openai_msg(self, stored: Dict[str, Any]) -> Dict[str, Any]:
        """Convert a stored message back to OpenAI format."""
        msg: Dict[str, Any] = {"role": stored["role"]}
        if stored.get("content") is not None:
            msg["content"] = stored["content"]
        if stored.get("tool_calls"):
            msg["tool_calls"] = stored["tool_calls"]
        if stored.get("tool_call_id"):
            msg["tool_call_id"] = stored["tool_call_id"]
        if stored.get("tool_name"):
            msg["name"] = stored["tool_name"]
        return msg

    # -- Connection access --------------------------------------------------

    @property
    def connection(self) -> sqlite3.Connection | None:
        """The live SQLite connection, or ``None`` once :meth:`close` has run.

        Exposed for read-oriented diagnostics and inspection -- integrity /
        quick checks, FTS sync counts, schema health -- that need ad-hoc
        queries the store does not wrap in a purpose-built method. Callers must
        treat it as read-only and tolerate ``None``; writes still go through the
        store's own methods so the ``_write_lock`` contract stays in one place.
        A raw handle is outside the close() exclusion: only diagnostics on an
        engine that is not being shut down may use it.
        """
        return self._conn

    @_open_conn
    def commit(self) -> None:
        """Commit pending writes on the store connection.

        Used by the backup path's cross-connection flush so callers do not reach
        the private connection. Requires a live connection: a closed store
        raises, matching direct ``_conn.commit()`` use.
        """
        self._conn.commit()

    @_open_conn
    def backup(self, dest: sqlite3.Connection) -> None:
        """Copy the store's database into the already-open ``dest`` connection.

        Thin wrapper over ``sqlite3.Connection.backup`` so callers snapshot the
        store without reaching its private connection. Requires a live
        connection, matching direct ``_conn.backup(dest)`` use.
        """
        self._conn.backup(dest)

    # -- Lifecycle ----------------------------------------------------------

    def close(self) -> None:
        lock = getattr(self, "_write_lock", None)
        if lock is None:  # __init__ failed before the lock existed: nothing was opened
            return
        # Same lock as every method that touches the connection: close waits for an in-flight
        # execute instead of freeing the connection under it (t_055f9d8d).
        with lock:
            conn = getattr(self, "_conn", None)
            if conn is None:
                return
            # Unpublish first so nothing re-enters the connection while it is being torn down.
            self._conn = None
            # Graceful shutdown hygiene: checkpoint committed WAL frames before
            # releasing the connection.  This does not run on crash/kill, and
            # PASSIVE can leave frames behind when another reader is active.
            try:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass  # best-effort only; don't let this mask the real close()
            conn.close()

    def __del__(self) -> None:  # pragma: no cover - defensive resource cleanup
        try:
            self.close()
        except Exception:
            pass
