"""What an external-content FTS5 index of lcm.db is, and the read-only checks of its structure and row count.

Moved out of ``db_bootstrap`` so that ``fts_integrity`` (the deep check) and ``db_bootstrap`` (schema, repair and
scheduling) share it without importing each other.
"""

from __future__ import annotations

import sqlite3
from typing import Iterable, Sequence


class ExternalContentFtsSpec:
    def __init__(
        self,
        *,
        table_name: str,
        content_table: str,
        content_rowid: str,
        indexed_column: str,
        trigger_sqls: Sequence[str],
    ) -> None:
        self.table_name = table_name
        self.content_table = content_table
        self.content_rowid = content_rowid
        self.indexed_column = indexed_column
        self.trigger_sqls = tuple(trigger_sqls)


def get_existing_table_names(conn: sqlite3.Connection, names: Iterable[str]) -> set[str]:
    existing: set[str] = set()
    for name in names:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name = ?",
            (name,),
        ).fetchone()
        if row and row[0]:
            existing.add(row[0])
    return existing


def _database_path_for_connection(conn: sqlite3.Connection | None, fallback: str = "") -> str:
    if conn is None:
        return fallback
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.DatabaseError:
        return fallback
    for row in rows:
        if len(row) >= 3 and row[1] == "main" and row[2]:
            return str(row[2])
    return fallback


def get_fts_shadow_table_names(table_name: str) -> list[str]:
    return [
        f"{table_name}_data",
        f"{table_name}_idx",
        f"{table_name}_docsize",
        f"{table_name}_config",
    ]


def quote_sql_identifier(identifier: str) -> str:
    if not identifier or not identifier.replace("_", "a").isalnum() or identifier[0].isdigit():
        raise ValueError(f"invalid SQL identifier: {identifier}")
    return f'"{identifier}"'


def _fts_structural_problem(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> str:
    """Why the FTS table needs a structural rebuild, or ``""`` when it is sound.

    Returns a short reason so the caller can LOG it: a structural rebuild of a
    2.5 M-row index is a 13-minute write transaction (measured 2026-09-24,
    fleet DB, twice in one hour) and until then it ran silently — the only
    trace was a ``PHASE=context_engine_load_slow`` line minutes later.
    """
    shadow_tables = get_fts_shadow_table_names(spec.table_name)
    existing_tables = get_existing_table_names(conn, [spec.table_name, *shadow_tables])
    if spec.table_name not in existing_tables:
        return "fts table missing"
    missing_shadows = [name for name in shadow_tables if name not in existing_tables]
    if missing_shadows:
        return "shadow table(s) missing: " + ", ".join(missing_shadows)

    try:
        info = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name = ?",
            (spec.table_name,),
        ).fetchone()
        sql = (info[0] if info else "") or ""
        normalized = sql.lower()
        if "virtual table" not in normalized or "using fts5" not in normalized:
            return f"not an fts5 virtual table: {sql[:120]!r}"

        columns = conn.execute(
            f"PRAGMA table_info({quote_sql_identifier(spec.table_name)})"
        ).fetchall()
        column_names = {row[1] for row in columns if len(row) > 1}
        if spec.indexed_column not in column_names:
            return (
                f"indexed column {spec.indexed_column!r} not in table_info "
                f"{sorted(column_names)!r}"
            )
    except sqlite3.DatabaseError as exc:
        # NOTE: this also fires on a TRANSIENT error (SQLITE_BUSY on the
        # schema read). Rebuilding on a transient error is a known hazard;
        # the reason is logged by the caller so the next incident says so.
        return f"schema probe raised {type(exc).__name__}: {exc}"

    return ""


def _fts_needs_rebuild_structural(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> bool:
    return bool(_fts_structural_problem(conn, spec))


def _fts_size_hint(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> int:
    """O(1) size hint for log lines (max rowid, never COUNT(*))."""
    try:
        row = conn.execute(
            f"SELECT MAX({quote_sql_identifier(spec.content_rowid)}) "
            f"FROM {quote_sql_identifier(spec.content_table)}"
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except sqlite3.DatabaseError:
        return -1


def _fts_count_parity_mismatch(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> bool:
    """True when the content table and the FTS index disagree on row count.

    O(rows): ``COUNT(*)`` on the content table is a full traversal (SQLite
    answers it from the smallest covering index, which is still a scan of every
    row — 2.5 M rows / 11 s cold on the fleet's largest DB), and the
    ``<fts>_docsize`` shadow count is a second full table scan. NEVER call this
    on the engine-load path: until 2026-09-24 it ran inside
    ``_fts_needs_rebuild_structural`` on every ``MessageStore``/``SummaryDAG``
    construction, under ``plugins.context_engine._LOAD_LOCK`` — the third
    Apollo boot-cost freeze (fork PR for card t_d3963974). It belongs to the
    throttled parity lane (``_should_run_parity_check``, background thread) and
    to explicit ``/lcm doctor`` paths only.
    """
    # Both counts MUST come from one read snapshot. Issued as two autocommit
    # statements, any ingest committing between them (the FTS insert trigger
    # runs inside the ingest's own transaction, so the pair is always
    # consistent at any single instant) made the counts differ — measured
    # 15/300 calls (5 %) under a concurrent writer — and the caller answered
    # with a FULL index rebuild: 13 min + 6.5 min on the fleet DB on
    # 2026-09-24, holding _LOAD_LOCK and the SQLite write lock, up to 12 turns
    # queued, every ingest failing "database is locked". A restart burst
    # (many concurrent loads + ingests) made at least one such false rebuild
    # near-certain. Wrapping the pair in a deferred transaction pins one WAL
    # snapshot for both reads without taking the write lock.
    opened_txn = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN")
            opened_txn = True
        try:
            content_count = conn.execute(
                f"SELECT COUNT(*) FROM {quote_sql_identifier(spec.content_table)}"
            ).fetchone()[0]
            # For an external-content FTS5 table, ``COUNT(*) FROM <fts>`` reads
            # through to the content table (so it can never reveal a lagging
            # index) and is O(index size). The ``<fts>_docsize`` shadow table
            # holds the true indexed-document count. Its existence is
            # guaranteed by the structural check callers run first.
            docsize_table = f"{spec.table_name}_docsize"
            fts_count = conn.execute(
                f"SELECT COUNT(*) FROM {quote_sql_identifier(docsize_table)}"
            ).fetchone()[0]
        finally:
            if opened_txn:
                conn.execute("COMMIT")
    except sqlite3.DatabaseError:
        return True
    return int(content_count or 0) != int(fts_count or 0)
