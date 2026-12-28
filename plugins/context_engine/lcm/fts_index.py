"""What an external-content FTS5 index of lcm.db is, and the read-only checks of its structure and row count.

Moved out of ``db_bootstrap`` so that ``fts_integrity`` (the deep check) and ``db_bootstrap`` (schema, repair and
scheduling) share it without importing each other.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Iterable, Sequence

from .sqlite_util import says_nothing_about_the_data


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
    Raises when a lock or an interrupt stopped the look: that is no sign of damage.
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
        if says_nothing_about_the_data(exc):
            raise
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
    """True when the content table and the FTS index disagree on row count. Raises when a lock or an interrupt
    stopped the count: that is no sign of damage.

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
    except sqlite3.DatabaseError as exc:
        if says_nothing_about_the_data(exc):
            raise
        return True
    return int(content_count or 0) != int(fts_count or 0)


# FTS5 shadow-table schemas (external content: no ``_content``). Used ONLY to let
# a DROP succeed on an index whose shadow table is gone.
_FTS5_SHADOW_STUBS = (
    ("_data", "(id INTEGER PRIMARY KEY, block BLOB)"),
    ("_idx", "(segid, term, pgno, PRIMARY KEY(segid, term)) WITHOUT ROWID"),
    ("_docsize", "(id INTEGER PRIMARY KEY, sz BLOB)"),
    ("_config", "(k PRIMARY KEY, v) WITHOUT ROWID"),
)


def _drop_fts_table(conn: sqlite3.Connection, table_name: str) -> None:
    quoted = quote_sql_identifier(table_name)
    try:
        conn.execute(f"DROP TABLE IF EXISTS {quoted}")
    except sqlite3.DatabaseError as exc:
        if says_nothing_about_the_data(exc):
            raise
        # DROP of an FTS5 table runs its constructor, which fails when
        # ``<name>_config`` is missing ("vtable constructor failed"). A
        # connection that had built the vtable before the damage hides this; any
        # fresh connection (every restart, the background rebuild) could never
        # repair it. Restore stub shadow tables plus the version row, then retry.
        # The caller's repair transaction still covers all of it.
        for suffix, columns in _FTS5_SHADOW_STUBS:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {quote_sql_identifier(table_name + suffix)} {columns}"
            )
        conn.execute(
            f"INSERT OR IGNORE INTO {quote_sql_identifier(table_name + '_config')}(k, v) "
            "VALUES('version', 4)"
        )
        # The two records an empty index has; without them the constructor calls the index corrupt.
        conn.execute(
            f"INSERT OR IGNORE INTO {quote_sql_identifier(table_name + '_data')}(id, block) "
            "VALUES(1, x''), (10, x'00000000000000')"
        )
        conn.execute(f"DROP TABLE IF EXISTS {quoted}")
    for shadow_name in get_fts_shadow_table_names(table_name):
        conn.execute(f"DROP TABLE IF EXISTS {quote_sql_identifier(shadow_name)}")


def _extract_trigger_name(trigger_sql: str) -> str | None:
    match = re.search(
        r"CREATE\s+TRIGGER\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_]*))",
        trigger_sql,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return None
    return match.group(1) or match.group(2)


def _drop_fts_triggers(conn: sqlite3.Connection, trigger_sqls: Sequence[str]) -> None:
    for trigger_sql in trigger_sqls:
        trigger_name = _extract_trigger_name(trigger_sql)
        if trigger_name:
            conn.execute(f"DROP TRIGGER IF EXISTS {quote_sql_identifier(trigger_name)}")


def index_writers(spec: ExternalContentFtsSpec) -> tuple[str, ...]:
    """The triggers that write the index. One that fills the content table itself is not among them."""
    return tuple(sql for sql in spec.trigger_sqls if spec.table_name.lower() in sql.lower())


def without_index_writers(spec: ExternalContentFtsSpec) -> ExternalContentFtsSpec:
    writers = index_writers(spec)
    return ExternalContentFtsSpec(
        table_name=spec.table_name, content_table=spec.content_table, content_rowid=spec.content_rowid,
        indexed_column=spec.indexed_column, trigger_sqls=[sql for sql in spec.trigger_sqls if sql not in writers])


def _normalize_trigger_sql(sql: str) -> str:
    """Canonicalize a CREATE TRIGGER statement for content comparison.

    SQLite stores triggers with ``IF NOT EXISTS`` stripped and the trailing
    ``;`` removed, so a byte compare against the spec's source SQL always
    mismatches. Normalize both sides (drop ``IF NOT EXISTS``, collapse
    whitespace, strip the terminator, lowercase) so the only differences that
    survive are real ones — e.g. a trigger body that still references a renamed
    column.
    """
    text = sql or ""
    text = re.sub(r"(?i)\bIF\s+NOT\s+EXISTS\s+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.rstrip(";").strip().lower()


def _fts_missing_triggers(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> bool:
    expected = {
        trigger_name
        for trigger_name in (_extract_trigger_name(sql) for sql in spec.trigger_sqls)
        if trigger_name
    }
    if not expected:
        return False
    placeholders = ",".join("?" for _ in expected)
    rows = conn.execute(
        f"SELECT name FROM sqlite_master WHERE type='trigger' AND name IN ({placeholders})",
        tuple(sorted(expected)),
    ).fetchall()
    existing = {str(row[0]) for row in rows if row and row[0]}
    return bool(expected - existing)


def _fts_stale_triggers(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> bool:
    """True if a trigger exists by name but its body has drifted from the spec.

    ``_fts_missing_triggers`` only checks existence by name, so a trigger left
    over from an older schema (e.g. one that still inserts a since-renamed
    column) passes that check while aborting every write at runtime. Compare the
    stored trigger body against the canonical spec SQL to catch that drift.
    """
    for trigger_sql in spec.trigger_sqls:
        name = _extract_trigger_name(trigger_sql)
        if not name:
            continue
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name = ?",
            (name,),
        ).fetchone()
        if row is None or row[0] is None:
            # Missing entirely — handled by _fts_missing_triggers; not "stale".
            continue
        if _normalize_trigger_sql(str(row[0])) != _normalize_trigger_sql(trigger_sql):
            return True
    return False
