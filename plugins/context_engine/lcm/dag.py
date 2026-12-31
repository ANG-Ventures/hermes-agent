"""Summary DAG — hierarchical compaction graph.

Each node is a summary of source material (raw messages or lower-depth
summaries). Nodes form a directed acyclic graph where edges point from
a summary to its sources.

Depth semantics:
  D0 — leaf summaries of raw messages (minutes timescale)
  D1 — condensation of D0 nodes (hours)
  D2 — condensation of D1 nodes (days)
  D3+ — further condensation (weeks/months)
"""

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .moved_rows import MovedRows, delete_in_steps, moved_rows
from .sqlite_util import guard_connection
from .db_bootstrap import (
    ExternalContentFtsSpec,
    add_column_if_missing,
    configure_connection,
    ensure_external_content_fts,
    integrity_flagged,
)
from .migrate_once import Opening, index_wants_a_look, migrate_once

_DELETE_SESSION_SCOPE_TABLE = "temp_lcm_delete_session_scope"
_DELETE_SESSION_SCOPE_INSERT_CHUNK = 512
_SHARED_NODES_TABLE = "temp_lcm_shared_nodes"
_NODE_SOURCES_TABLE = "temp_lcm_node_sources"
_NAMED_MESSAGES_TABLE = "temp_lcm_named_messages"
#: ``metadata`` keys: when ``lcm_deleted_messages`` last got an id, and how many ids its last trim left.
_IDS_NOTED_AT, _IDS_KEPT = "deleted_messages_noted_at", "deleted_messages_kept"
#: The ids are trimmed when there are this many more than twice what the last trim left: it reads every summary's sources.
_TRIM_FROM_IDS = 100_000
#: ... and none was added for this long. The host's last look at a deleted chat comes 120 s after the last id at the
#: earliest (``session_retention.CONTEXT_FORGET_CONFIRM_S``), so a summary that was being written meanwhile is there.
_TRIM_AFTER_S = 120.0
_TRIM_STEP_IDS = 20_000
from .search_query import (
    AGE_DECAY_RATE,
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
    should_apply_directness_rank_adjustment,
)
from .store import _normalize_source_value, _UNKNOWN_SOURCE, _legacy_blank_source_clause
from .config import LCMConfig
from .ingest_protection import redact_sensitive_value
from .storage_security import ensure_lcm_file_permissions


logger = logging.getLogger(__name__)


def _build_search_order_by(sort: str | None, recency_expr: str) -> str:
    normalized = normalize_search_sort(sort)
    if normalized == "relevance":
        return f"rank ASC, {recency_expr} DESC"
    if normalized == "hybrid":
        return (
            f"(rank / (1 + (MAX(0.0, ((strftime('%s','now') - {recency_expr}) / 3600.0)) * {AGE_DECAY_RATE}))) ASC, "
            f"{recency_expr} DESC"
        )
    return f"{recency_expr} DESC"


def _fallback_result_sort_key(node: "SummaryNode", sort: str | None) -> tuple[float, float, float]:
    normalized = normalize_search_sort(sort)
    score = float(node.search_rank or 0.0) * -1.0
    recency = float(node.latest_at or node.created_at or 0.0)
    directness = float(node.search_directness or 0.0)

    if normalized == "relevance":
        return (-score, -directness, -recency)
    if normalized == "hybrid":
        age_hours = max(0.0, (time.time() - recency) / 3600.0)
        blended = score / (1 + (age_hours * AGE_DECAY_RATE))
        return (-blended, -directness, -recency)
    return (-recency, -score, -directness)


def _fts_result_sort_key(node: "SummaryNode", sort: str | None) -> tuple[float, float, float]:
    normalized = normalize_search_sort(sort)
    rank = node.search_rank
    rank_value = float(rank) if rank is not None else float("inf")
    recency = float(node.latest_at or node.created_at or 0.0)
    directness = float(node.search_directness or 0.0)

    if normalized == "relevance":
        return (rank_value, -directness, -recency)
    if normalized == "hybrid":
        age_hours = max(0.0, (time.time() - recency) / 3600.0)
        strength = (-rank_value) if rank is not None else float("-inf")
        blended_strength = strength / (1 + (age_hours * AGE_DECAY_RATE)) if rank is not None else float("-inf")
        return (-blended_strength, -directness, -recency)
    return (-recency, rank_value, 0.0)


def _fts_primary_value(node: "SummaryNode", sort: str | None) -> float:
    normalized = normalize_search_sort(sort)
    rank = node.search_rank
    rank_value = float(rank) if rank is not None else float("inf")
    if normalized == "hybrid":
        recency = float(node.latest_at or node.created_at or 0.0)
        age_hours = max(0.0, (time.time() - recency) / 3600.0)
        strength = (-rank_value) if rank is not None else float("-inf")
        blended_strength = strength / (1 + (age_hours * AGE_DECAY_RATE)) if rank is not None else float("-inf")
        return -blended_strength
    return rank_value


def build_nodes_fts_spec() -> ExternalContentFtsSpec:
    return ExternalContentFtsSpec(
        table_name="nodes_fts",
        content_table="summary_nodes",
        content_rowid="node_id",
        indexed_column="summary",
        trigger_sqls=(
            """
            CREATE TRIGGER IF NOT EXISTS nodes_fts_insert
                AFTER INSERT ON summary_nodes BEGIN
                INSERT INTO nodes_fts(rowid, summary)
                    VALUES (new.node_id, new.summary);
            END;
            """,
            """
            CREATE TRIGGER IF NOT EXISTS nodes_fts_delete
                AFTER DELETE ON summary_nodes BEGIN
                INSERT INTO nodes_fts(nodes_fts, rowid, summary)
                    VALUES('delete', old.node_id, old.summary);
            END;
            """,
        ),
    )


@dataclass
class SummaryNode:
    """A single node in the summary DAG."""
    node_id: int = 0
    session_id: str = ""
    depth: int = 0
    summary: str = ""
    token_count: int = 0
    source_token_count: int = 0  # total tokens of source material
    source_ids: List[int] = field(default_factory=list)  # store_ids or node_ids
    source_type: str = "messages"  # "messages" or "nodes"
    created_at: float = 0.0
    earliest_at: float | None = None
    latest_at: float | None = None
    expand_hint: str = ""  # "Expand for details about: ..."
    search_rank: float | None = None
    search_directness: float = 0.0


class SummaryDAG:
    """SQLite-backed DAG of summary nodes."""

    DELETE_SESSION_SCOPE_TABLE = _DELETE_SESSION_SCOPE_TABLE

    def __init__(self, db_path: str | Path, *, ingest_protection_config=None):
        self.db_path = Path(db_path)
        ensure_lcm_file_permissions(self.db_path)
        self._ingest_protection_config = ingest_protection_config or LCMConfig(database_path=str(self.db_path))
        self._conn: Optional[sqlite3.Connection] = None
        self._db_lock = threading.RLock()
        self._init_db()

    @property
    def connection(self) -> Optional[sqlite3.Connection]:
        """The live SQLite connection, or ``None`` once :meth:`close` has run.

        Exposed for read-oriented diagnostics and inspection -- FTS sync counts,
        integrity checks, latest-node lookups -- that need ad-hoc queries the DAG
        does not wrap in a purpose-built method. Callers must treat it as
        read-only and tolerate ``None``; writes still go through the DAG's own
        methods so the ``_db_lock`` contract stays in one place.
        """
        return self._conn

    def _init_db(self):
        self._conn = guard_connection(sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False))
        assert self._conn is not None
        conn = self._conn
        opening, index = Opening(conn, self.db_path, "nodes"), build_nodes_fts_spec()
        configure_connection(conn)
        if opening.known and not index_wants_a_look(conn, index):
            return
        self._create_homes(conn)
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS summary_nodes (
                node_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                depth INTEGER NOT NULL DEFAULT 0,
                summary TEXT NOT NULL,
                token_count INTEGER DEFAULT 0,
                source_token_count INTEGER DEFAULT 0,
                source_ids TEXT NOT NULL DEFAULT '[]',
                source_type TEXT NOT NULL DEFAULT 'messages',
                created_at REAL NOT NULL,
                earliest_at REAL,
                latest_at REAL,
                expand_hint TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_nodes_session_depth
                ON summary_nodes(session_id, depth, created_at);
            CREATE INDEX IF NOT EXISTS idx_nodes_session_node
                ON summary_nodes(session_id, node_id);
            CREATE INDEX IF NOT EXISTS idx_nodes_session_depth_node
                ON summary_nodes(session_id, depth, node_id);

            -- Whose a summary is, once its sources are gone (fork, t_5b429613): ids, no text.
            -- A node that went: its sources, or none when all it was made from is of chats a user deleted.
            CREATE TABLE IF NOT EXISTS lcm_gone_nodes (
                node_id INTEGER PRIMARY KEY, source_type TEXT NOT NULL, source_ids TEXT NOT NULL);
            -- The messages of the chats a user deleted.
            CREATE TABLE IF NOT EXISTS lcm_deleted_messages (store_id INTEGER PRIMARY KEY);
            -- The deleted chats that still have a node here, because it also covers a living chat.
            CREATE TABLE IF NOT EXISTS lcm_deleted_chats (session_id TEXT PRIMARY KEY) WITHOUT ROWID;

            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT
            );
        """)
        repair = ensure_external_content_fts(conn, index)
        migrate_once(conn)
        self._ensure_source_window_columns()
        conn.commit()
        opening.finish(index, repair)
        ensure_lcm_file_permissions(self.db_path)

    def _create_homes(self, conn: sqlite3.Connection) -> None:
        """``lcm_homes``: the homes whose engines opened this file, and under which path. An empty home: the file, or the
        archive beside it, held messages before homes were noted, so whose they are is not known. One write does both,
        because an existing table is taken to say it all."""
        there = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
        if conn.execute(there, ("lcm_homes",)).fetchone():
            return
        with conn, moved_rows(self.db_path) as moved:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(there, ("lcm_homes",)).fetchone():  # another process was first
                return
            conn.execute("CREATE TABLE lcm_homes (home TEXT NOT NULL, store_path TEXT NOT NULL, "
                         "PRIMARY KEY (home, store_path)) WITHOUT ROWID")
            holds = conn.execute(there, ("messages",)).fetchone() and conn.execute("SELECT 1 FROM messages LIMIT 1").fetchone()
            if holds or moved.may_hold_any():
                conn.execute("INSERT INTO lcm_homes(home, store_path) VALUES('', ?)", (os.path.realpath(self.db_path),))

    def _ensure_source_window_columns(self) -> None:
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(summary_nodes)").fetchall()
        }
        add_column_if_missing(
            self._conn, columns, "earliest_at",
            "ALTER TABLE summary_nodes ADD COLUMN earliest_at REAL",
        )
        add_column_if_missing(
            self._conn, columns, "latest_at",
            "ALTER TABLE summary_nodes ADD COLUMN latest_at REAL",
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_nodes_session_latest ON summary_nodes(session_id, latest_at, created_at)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_nodes_session_node "
            "ON summary_nodes(session_id, node_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_nodes_session_depth_node "
            "ON summary_nodes(session_id, depth, node_id)"
        )

    # -- Whose file this is ---------------------------------------------------

    def note_home(self, hermes_home: str) -> None:
        """Every engine names its home before it writes a message, so ``other_homes`` misses none. "" notes nothing: a
        script's engine has no home, and one that only deletes is no user of the file."""
        home, path = os.path.realpath(hermes_home), os.path.realpath(self.db_path)
        if not hermes_home or not os.path.exists(path):  # an in-memory database has no second home
            return
        with self._db_lock:
            conn = self._conn
            assert conn is not None
            if not conn.execute("SELECT 1 FROM lcm_homes WHERE home = ? AND store_path = ?", (home, path)).fetchone():
                conn.execute("INSERT OR IGNORE INTO lcm_homes(home, store_path) VALUES(?, ?)", (home, path))
                conn.commit()

    @staticmethod
    def other_homes(conn: sqlite3.Connection, db_path: str | Path, hermes_home: str) -> list[str]:
        """The other homes that use the file, "" for one that may have before homes were noted. A file that two homes used
        is still theirs where it was moved or copied to; one that a single home used is not, else no copied home could
        delete anything."""
        path, home = os.path.realpath(db_path), os.path.realpath(hermes_home)
        homes_at: dict[str, set[str]] = {}
        for noted, at in conn.execute("SELECT home, store_path FROM lcm_homes"):
            homes_at.setdefault(at, set()).add(noted)
        others: set[str] = set()
        for at, homes in homes_at.items():
            others |= homes if at == path or len(homes - {""}) > 1 else homes & {""}
        return sorted(others - {home})

    # -- Write --------------------------------------------------------------

    def add_node(self, node: SummaryNode) -> int:
        """Insert a summary node and return its node_id."""
        # Fork: redact sensitive values before persisting (summary_nodes are
        # durable). Combined with upstream's _db_lock concurrency guard.
        summary = str(redact_sensitive_value(node.summary, self._ingest_protection_config) or "")
        expand_hint = str(redact_sensitive_value(node.expand_hint, self._ingest_protection_config) or "")
        with self._db_lock:
            cur = self._conn.execute(
                """INSERT INTO summary_nodes
                   (session_id, depth, summary, token_count, source_token_count,
                    source_ids, source_type, created_at, earliest_at, latest_at, expand_hint)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    node.session_id,
                    node.depth,
                    summary,
                    node.token_count,
                    node.source_token_count,
                    json.dumps(node.source_ids),
                    node.source_type,
                    node.created_at or time.time(),
                    node.earliest_at,
                    node.latest_at,
                    expand_hint,
                ),
            )
            self._conn.commit()
        ensure_lcm_file_permissions(self.db_path)
        node.summary = summary
        node.expand_hint = expand_hint
        node.node_id = cur.lastrowid
        return node.node_id

    @staticmethod
    def stage_delete_session_scope(
        conn: sqlite3.Connection,
        session_ids: Collection[str],
        *,
        moved: MovedRows | None = None,
    ) -> int:
        """Stage an arbitrarily large caller-owned session scope in TEMP SQL.

        With ``moved``, the messages that are no longer in this database, ``delete_node_batch`` leaves the scope's
        nodes that also summarize a session outside it. They are found through the raw messages, so stage before
        those are deleted, in either file.
        """
        normalized = tuple(sorted({str(value) for value in session_ids if value}))
        conn.execute(
            f"CREATE TEMP TABLE IF NOT EXISTS {_DELETE_SESSION_SCOPE_TABLE}("
            "session_id TEXT PRIMARY KEY) WITHOUT ROWID"
        )
        conn.execute(f"DELETE FROM {_DELETE_SESSION_SCOPE_TABLE}")
        for offset in range(0, len(normalized), _DELETE_SESSION_SCOPE_INSERT_CHUNK):
            conn.executemany(
                f"INSERT INTO {_DELETE_SESSION_SCOPE_TABLE}(session_id) VALUES(?)",
                ((value,) for value in normalized[offset:offset + _DELETE_SESSION_SCOPE_INSERT_CHUNK]),
            )
        conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS {_SHARED_NODES_TABLE}("
                     "node_id INTEGER PRIMARY KEY, unknown INTEGER NOT NULL DEFAULT 0)")
        conn.execute(f"DELETE FROM {_SHARED_NODES_TABLE}")
        if moved is not None:
            SummaryDAG._stage_shared_nodes(conn, moved, set(normalized))
        return len(normalized)

    @staticmethod
    def begin_delete(conn: sqlite3.Connection, session_ids: Collection[str], *, moved: MovedRows | None,
                     still_deleted: Callable[[Collection[str]], set[str]] | None) -> None:
        """Open the write transaction of a delete with its scope staged. Staging reads every source of every node, which
        took 4.6 s for a chat of 400,000 messages, so it runs before the lock is taken, and again under it only when
        the scope has other nodes by then. ``still_deleted`` is asked under the lock, where no chat can store anything:
        one that has come back leaves the scope with all it has. With ``moved``, the scope takes in the chats deleted
        earlier that left a shared node here: this delete may take the last living chat it covers."""
        def scope() -> set[str]:
            asked = set(session_ids)
            if moved is not None:
                asked.update(row[0] for row in conn.execute("SELECT session_id FROM lcm_deleted_chats"))
            return asked if still_deleted is None else set(still_deleted(asked))

        scoped = (f"SELECT n.node_id FROM {_DELETE_SESSION_SCOPE_TABLE} AS scope "
                  "JOIN summary_nodes AS n ON n.session_id = scope.session_id ORDER BY n.node_id")
        if moved is not None:
            theirs = moved.noted()
            for at in range(0, len(theirs), 10_000):  # a write each; what a chat that comes back has is found before this
                SummaryDAG.note_deleted_messages(conn, theirs[at:at + 10_000])
                conn.commit()
        before = scope()
        conn.execute("BEGIN")
        SummaryDAG.stage_delete_session_scope(conn, before, moved=moved)
        staged = conn.execute(scoped).fetchall()
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        left = scope()
        if left != before or conn.execute(scoped).fetchall() != staged:
            SummaryDAG.stage_delete_session_scope(conn, left, moved=moved)

    @staticmethod
    def note_deleted_messages(conn: sqlite3.Connection, store_ids: Collection[int]) -> None:
        if store_ids:
            conn.executemany("INSERT OR IGNORE INTO lcm_deleted_messages(store_id) VALUES(?)", ((i,) for i in store_ids))
            SummaryDAG._set_number(conn, _IDS_NOTED_AT, time.time())

    @staticmethod
    def _number(conn: sqlite3.Connection, key: str) -> float:
        row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
        return float(row[0]) if row else 0.0

    @staticmethod
    def _set_number(conn: sqlite3.Connection, key: str, value: float) -> None:
        conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES(?, ?)", (key, str(value)))

    @staticmethod
    def trim_deleted_messages(conn: sqlite3.Connection) -> int:
        """Drop the ids of deleted messages that no summary names, here or in ``lcm_gone_nodes`` -> how many went. The
        summaries are read off the write lock; those written since are read under it, before each short delete."""
        noted_at = SummaryDAG._number(conn, _IDS_NOTED_AT)
        count = conn.execute("SELECT COUNT(*) FROM lcm_deleted_messages").fetchone()[0]
        if count <= 2 * SummaryDAG._number(conn, _IDS_KEPT) + _TRIM_FROM_IDS or time.time() - noted_at < _TRIM_AFTER_S:
            return 0
        name_messages = (f"INSERT OR IGNORE INTO {_NAMED_MESSAGES_TABLE}(store_id) SELECT CAST(j.value AS INTEGER) "
                         "FROM {} AS n JOIN json_each(n.source_ids) AS j WHERE n.source_type = 'messages' AND n.node_id > ?")
        last_node = "SELECT COALESCE(MAX(node_id), 0) FROM summary_nodes"
        conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS {_NAMED_MESSAGES_TABLE}(store_id INTEGER PRIMARY KEY)")
        conn.execute(f"DELETE FROM {_NAMED_MESSAGES_TABLE}")
        conn.commit()
        try:
            conn.execute("BEGIN")
            read_to = conn.execute(last_node).fetchone()[0]
            for table in ("summary_nodes", "lcm_gone_nodes"):
                conn.execute(name_messages.format(table), (-1,))
            conn.commit()
            done_to, more = -1, True
            while more:
                conn.execute("BEGIN IMMEDIATE")
                if SummaryDAG._number(conn, _IDS_NOTED_AT) != noted_at:  # another delete is at it
                    conn.rollback()
                    break
                conn.execute(name_messages.format("summary_nodes"), (read_to,))
                read_to = max(read_to, conn.execute(last_node).fetchone()[0])
                step_to, more = conn.execute(
                    "SELECT MAX(store_id), COUNT(*) = ? FROM (SELECT store_id FROM lcm_deleted_messages "
                    "WHERE store_id > ? ORDER BY store_id LIMIT ?)", (_TRIM_STEP_IDS, done_to, _TRIM_STEP_IDS)).fetchone()
                conn.execute("DELETE FROM lcm_deleted_messages WHERE store_id > ? AND store_id <= ? "
                             f"AND store_id NOT IN (SELECT store_id FROM {_NAMED_MESSAGES_TABLE})", (done_to, step_to))
                done_to = step_to
                if not more:
                    SummaryDAG._set_number(conn, _IDS_KEPT, conn.execute(
                        "SELECT COUNT(*) FROM lcm_deleted_messages").fetchone()[0])
                conn.commit()
            return count - conn.execute("SELECT COUNT(*) FROM lcm_deleted_messages").fetchone()[0]
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.execute(f"DELETE FROM {_NAMED_MESSAGES_TABLE}")
            conn.commit()

    @staticmethod
    def note_shared_leftovers(conn: sqlite3.Connection, *, sure: bool) -> None:
        """Of the scope, whose nodes were just deleted, keep the chats that left one because of a living chat. A node
        whose sources are nowhere never goes, so it is not looked at again; unless not *sure*: the archive could not be
        read."""
        conn.execute("DELETE FROM lcm_deleted_chats")  # the chats it named are in the scope, so what they left is noted again
        conn.execute(f"INSERT OR IGNORE INTO lcm_deleted_chats(session_id) SELECT n.session_id FROM {_SHARED_NODES_TABLE} "
                     "AS shared JOIN summary_nodes AS n ON n.node_id = shared.node_id WHERE NOT (shared.unknown AND ?)", (sure,))

    @staticmethod
    def _stage_shared_nodes(conn: sqlite3.Connection, moved: MovedRows, session_ids: set[str]) -> None:
        """Walk each scoped node's whole source tree. It is shared when a node or a message in there is of another
        session. A source that is gone counts as what the delete or ``/new`` that took it noted. One without a note
        proves nothing: the node stays too, because a wrong delete cannot be undone."""
        conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS {_NODE_SOURCES_TABLE}("
                     "root_id INTEGER, source_type TEXT, source_id INTEGER)")
        conn.execute(f"DELETE FROM {_NODE_SOURCES_TABLE}")
        conn.execute(
            f"""
            WITH RECURSIVE walk(root_id, source_type, source_id) AS (
                SELECT n.node_id, n.source_type, CAST(j.value AS INTEGER)
                FROM {_DELETE_SESSION_SCOPE_TABLE} AS scope
                JOIN summary_nodes AS n ON n.session_id = scope.session_id
                JOIN json_each(n.source_ids) AS j
                UNION
                SELECT walk.root_id, COALESCE(child.source_type, gone.source_type), CAST(j.value AS INTEGER)
                FROM walk
                LEFT JOIN summary_nodes AS child ON child.node_id = walk.source_id
                LEFT JOIN lcm_gone_nodes AS gone ON gone.node_id = walk.source_id
                JOIN json_each(COALESCE(child.source_ids, gone.source_ids, '[]')) AS j
                WHERE walk.source_type = 'nodes'
            )
            INSERT INTO {_NODE_SOURCES_TABLE} SELECT root_id, source_type, source_id FROM walk
            """
        )
        for source_type, table, key in (("messages", "messages", "store_id"), ("nodes", "summary_nodes", "node_id")):
            conn.execute(
                f"INSERT OR IGNORE INTO {_SHARED_NODES_TABLE}(node_id) SELECT walk.root_id "
                f"FROM {_NODE_SOURCES_TABLE} AS walk JOIN {table} AS source ON source.{key} = walk.source_id "
                "WHERE walk.source_type = ? AND NOT EXISTS (SELECT 1 "
                f"FROM {_DELETE_SESSION_SCOPE_TABLE} AS scope WHERE scope.session_id = source.session_id)",
                (source_type,),
            )
        absent = {source_type: [int(row[0]) for row in conn.execute(
            f"SELECT DISTINCT walk.source_id FROM {_NODE_SOURCES_TABLE} AS walk WHERE walk.source_type = ? "
            f"AND walk.root_id NOT IN (SELECT node_id FROM {_SHARED_NODES_TABLE}) "
            f"AND NOT EXISTS (SELECT 1 FROM {table} AS source WHERE source.{key} = walk.source_id)", (source_type,),
        ).fetchall()] for source_type, table, key in (
            ("messages", "messages", "store_id"), ("nodes", "summary_nodes", "node_id"))}
        # lcm-archive.db before the notes: a deleted chat that came back can have messages there again.
        others, nowhere = moved.not_theirs(absent["messages"], session_ids)
        SummaryDAG._keep_nodes_over(conn, "messages", others)
        unknown = sum(SummaryDAG._keep_nodes_over(conn, source_type, source_ids, but_in=noted) for source_type, source_ids, noted in (
            ("messages", nowhere, "SELECT store_id FROM lcm_deleted_messages"),
            ("nodes", absent["nodes"], "SELECT node_id FROM lcm_gone_nodes")))
        if unknown:
            logger.info("LCM keeps %d summary node(s) of deleted session(s): what they were made from is in neither "
                        "lcm.db nor lcm-archive.db, so they may also cover another session", unknown)

    @staticmethod
    def _keep_nodes_over(conn: sqlite3.Connection, source_type: str, source_ids: Collection[int], *, but_in: str = "") -> int:
        """Stage the scoped nodes with one of these sources as shared; returns how many were not yet. With *but_in*,
        the ids that are noted, the other sources are of an unknown chat."""
        return conn.execute(
            f"INSERT OR IGNORE INTO {_SHARED_NODES_TABLE}(node_id, unknown) SELECT root_id, ? FROM {_NODE_SOURCES_TABLE} "
            "WHERE source_type = ? AND source_id IN (SELECT value FROM json_each(?))"
            + (f" AND source_id NOT IN ({but_in})" if but_in else ""),
            (bool(but_in), source_type, json.dumps(sorted(source_ids))),
        ).rowcount

    @staticmethod
    def delete_node_batch(
        conn: sqlite3.Connection,
        session_ids: Sequence[str],
        *,
        min_depth: int | None = None,
        batch_size: int = 256,
        staged_scope: bool = False,
        users_delete: bool = False,
    ) -> list[int]:
        """Delete and return one deterministic, SQL-bounded node-id batch.

        A node that goes leaves its sources in ``lcm_gone_nodes`` when a summary above it stays (``min_depth``), and
        with ``users_delete`` only that it is gone: a node that is deleted then covers no chat but deleted ones.

        The caller owns transaction boundaries. Temporal invalidation remains
        trigger-owned; the returned exact ids are for external consumers such
        as the embedding purge and are never pre-enumerated corpus-wide.
        """
        limit = max(1, min(256, int(batch_size)))
        if not staged_scope and not SummaryDAG.stage_delete_session_scope(conn, session_ids):
            return []
        where = f"n.node_id NOT IN (SELECT node_id FROM {_SHARED_NODES_TABLE})"
        args: list[object] = []
        order = "n.session_id, n.node_id"
        if min_depth is not None:
            where += " AND n.depth < ?"
            args.append(int(min_depth))
            order = "n.session_id, n.depth, n.node_id"
        rows = conn.execute(
            f"SELECT n.node_id FROM summary_nodes AS n "
            f"JOIN {_DELETE_SESSION_SCOPE_TABLE} AS scope "
            f"ON scope.session_id = n.session_id WHERE {where} "
            f"ORDER BY {order} LIMIT ?",
            (*args, limit),
        ).fetchall()
        node_ids = [int(row[0]) for row in rows]
        if node_ids:
            id_placeholders = ",".join("?" for _ in node_ids)
            if users_delete or (min_depth is not None and conn.execute(
                    f"SELECT 1 FROM {_DELETE_SESSION_SCOPE_TABLE} AS scope JOIN summary_nodes AS n "
                    "ON n.session_id = scope.session_id WHERE n.depth >= ? LIMIT 1", (int(min_depth),)).fetchone()):
                conn.execute(
                    "INSERT OR REPLACE INTO lcm_gone_nodes(node_id, source_type, source_ids) SELECT node_id, source_type, "
                    f"iif(?, '[]', source_ids) FROM summary_nodes WHERE node_id IN ({id_placeholders})",
                    (users_delete, *node_ids))
            conn.execute(
                f"DELETE FROM summary_nodes WHERE node_id IN ({id_placeholders})",
                node_ids,
            )
        return node_ids

    def _delete_nodes_batched(
        self,
        session_id: str,
        *,
        min_depth: int | None,
        on_deleted_batch: Callable[[list[int]], None] | None,
    ) -> int:
        deleted = 0
        while True:
            with self._db_lock:
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                    node_ids = self.delete_node_batch(
                        self._conn,
                        (session_id,),
                        min_depth=min_depth,
                    )
                    self._conn.commit()
                except Exception:
                    self._conn.rollback()
                    raise
            if not node_ids:
                return deleted
            deleted += len(node_ids)
            if on_deleted_batch is not None:
                on_deleted_batch(node_ids)

    def delete_below_depth(
        self,
        session_id: str,
        min_depth: int,
        *,
        on_deleted_batch: Callable[[list[int]], None] | None = None,
    ) -> int:
        """Delete all nodes for a session with depth < min_depth.

        Returns the number of deleted nodes. Used during session reset
        to retain only high-level summaries across sessions.
        """
        return self._delete_nodes_batched(
            session_id,
            min_depth=min_depth,
            on_deleted_batch=on_deleted_batch,
        )

    def delete_session_nodes(
        self,
        session_id: str,
        *,
        on_deleted_batch: Callable[[list[int]], None] | None = None,
    ) -> int:
        """Delete all nodes for a session. Returns count deleted."""
        return self._delete_nodes_batched(
            session_id,
            min_depth=None,
            on_deleted_batch=on_deleted_batch,
        )

    def reassign_session_nodes(self, old_session_id: str, new_session_id: str) -> int:
        """Move all nodes from one session_id to another.

        Used for /new carry-over where retained summaries should become part of
        the fresh session while preserving node IDs and node-to-node links.
        """
        with self._db_lock:
            cur = self._conn.execute(
                "UPDATE summary_nodes SET session_id = ? WHERE session_id = ?",
                (new_session_id, old_session_id),
            )
            moved = cur.rowcount
            self._conn.commit()
        return moved

    # -- Read ---------------------------------------------------------------

    def get_node(self, node_id: int) -> Optional[SummaryNode]:
        row = self._conn.execute(
            "SELECT * FROM summary_nodes WHERE node_id = ?", (node_id,)
        ).fetchone()
        return self._row_to_node(row) if row else None

    def get_session_nodes(self, session_id: str,
                          depth: int | None = None,
                          limit: int = 1000) -> List[SummaryNode]:
        """Get nodes for a session, optionally filtered by depth."""
        with self._db_lock:
            if depth is not None:
                rows = self._conn.execute(
                    """SELECT * FROM summary_nodes
                       WHERE session_id = ? AND depth = ?
                       ORDER BY created_at LIMIT ?""",
                    (session_id, depth, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """SELECT * FROM summary_nodes
                       WHERE session_id = ?
                       ORDER BY depth, created_at LIMIT ?""",
                    (session_id, limit),
                ).fetchall()
        return [self._row_to_node(r) for r in rows]

    def get_session_node_ids_below_depth(
        self, session_id: str, min_depth: int | None
    ) -> List[int]:
        """All node ids for a session that a reset would delete, UNBOUNDED.

        ``min_depth=None`` returns every node id (the retain=0 case); otherwise it
        returns ids with ``depth < min_depth``. Unlike :meth:`get_session_nodes`
        (which caps at ``limit=1000``), this returns the complete set so
        deletion-driven rollup staleness covers every removed node, not just the
        first 1000.
        """
        with self._db_lock:
            if min_depth is None:
                rows = self._conn.execute(
                    "SELECT node_id FROM summary_nodes WHERE session_id = ?",
                    (session_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT node_id FROM summary_nodes WHERE session_id = ? AND depth < ?",
                    (session_id, min_depth),
                ).fetchall()
        return [int(r[0]) for r in rows if r[0] is not None]

    def count_at_depth(self, session_id: str, depth: int) -> int:
        """Count nodes at a specific depth for a session."""
        with self._db_lock:
            row = self._conn.execute(
                """SELECT COUNT(*) FROM summary_nodes
                   WHERE session_id = ? AND depth = ?""",
                (session_id, depth),
            ).fetchone()
        return row[0] if row else 0

    def get_session_node_count(self, session_id: str) -> int:
        """Count summary nodes for a session without loading node rows."""
        row = self._conn.execute(
            "SELECT COUNT(*) FROM summary_nodes WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row[0] if row else 0)

    def get_session_depth_stats(self, session_id: str) -> Dict[int, Dict[str, int]]:
        """Aggregate per-depth node/token stats for a session."""
        rows = self._conn.execute(
            """SELECT depth,
                      COUNT(*) AS count,
                      COALESCE(SUM(token_count), 0) AS tokens,
                      COALESCE(SUM(source_token_count), 0) AS source_tokens
               FROM summary_nodes
               WHERE session_id = ?
               GROUP BY depth
               ORDER BY depth""",
            (session_id,),
        ).fetchall()
        return {
            int(row[0]): {
                "count": int(row[1] or 0),
                "tokens": int(row[2] or 0),
                "source_tokens": int(row[3] or 0),
            }
            for row in rows
        }

    def get_session_depth_samples(
        self,
        session_id: str,
        *,
        per_depth_limit: int = 20,
        depths: List[int] | None = None,
    ) -> Dict[int, List[SummaryNode]]:
        """Return a bounded ordered sample of nodes per depth."""
        if per_depth_limit <= 0:
            return {}
        if depths is None:
            depth_rows = self._conn.execute(
                """SELECT DISTINCT depth FROM summary_nodes
                   WHERE session_id = ?
                   ORDER BY depth""",
                (session_id,),
            ).fetchall()
            depths = [int(row[0]) for row in depth_rows]

        samples: Dict[int, List[SummaryNode]] = {}
        for depth in depths:
            rows = self._conn.execute(
                """SELECT * FROM summary_nodes
                   WHERE session_id = ? AND depth = ?
                   ORDER BY created_at LIMIT ?""",
                (session_id, depth, per_depth_limit),
            ).fetchall()
            samples[int(depth)] = [self._row_to_node(row) for row in rows]
        return samples

    def get_session_node_count(self, session_id: str) -> int:
        """Count summary nodes for a session without loading node rows."""
        row = self._conn.execute(
            "SELECT COUNT(*) FROM summary_nodes WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row[0] if row else 0)

    def get_session_depth_stats(self, session_id: str) -> Dict[int, Dict[str, int]]:
        """Aggregate per-depth node/token stats for a session."""
        rows = self._conn.execute(
            """SELECT depth,
                      COUNT(*) AS count,
                      COALESCE(SUM(token_count), 0) AS tokens,
                      COALESCE(SUM(source_token_count), 0) AS source_tokens
               FROM summary_nodes
               WHERE session_id = ?
               GROUP BY depth
               ORDER BY depth""",
            (session_id,),
        ).fetchall()
        return {
            int(row[0]): {
                "count": int(row[1] or 0),
                "tokens": int(row[2] or 0),
                "source_tokens": int(row[3] or 0),
            }
            for row in rows
        }

    def get_session_depth_samples(
        self,
        session_id: str,
        *,
        per_depth_limit: int = 20,
        depths: List[int] | None = None,
    ) -> Dict[int, List[SummaryNode]]:
        """Return a bounded ordered sample of nodes per depth."""
        if per_depth_limit <= 0:
            return {}
        if depths is None:
            depth_rows = self._conn.execute(
                """SELECT DISTINCT depth FROM summary_nodes
                   WHERE session_id = ?
                   ORDER BY depth""",
                (session_id,),
            ).fetchall()
            depths = [int(row[0]) for row in depth_rows]

        samples: Dict[int, List[SummaryNode]] = {}
        for depth in depths:
            rows = self._conn.execute(
                """SELECT * FROM summary_nodes
                   WHERE session_id = ? AND depth = ?
                   ORDER BY created_at LIMIT ?""",
                (session_id, depth, per_depth_limit),
            ).fetchall()
            samples[int(depth)] = [self._row_to_node(row) for row in rows]
        return samples

    def get_uncondensed_at_depth(self, session_id: str, depth: int,
                                  limit: int = 100) -> List[SummaryNode]:
        """Get nodes at a depth that haven't been condensed yet.

        A node is 'uncondensed' if it's not referenced as a source by
        any higher-depth node.
        """
        with self._db_lock:
            rows = self._conn.execute(
                """SELECT n.* FROM summary_nodes n
                   WHERE n.session_id = ? AND n.depth = ?
                   AND n.node_id NOT IN (
                       SELECT json_each.value FROM summary_nodes p,
                       json_each(p.source_ids)
                       WHERE p.session_id = ? AND p.depth > ? AND p.source_type = 'nodes'
                   )
                   ORDER BY n.created_at LIMIT ?""",
                (session_id, depth, session_id, depth, limit),
            ).fetchall()
        return [self._row_to_node(r) for r in rows]

    # -- Search -------------------------------------------------------------

    def search(self, query: str, session_id: str | None = None,
               limit: int = 20, sort: str | None = None,
               source: str | None = None) -> List[SummaryNode]:
        """FTS5 search across summary nodes.

        Retrieval contract:
        - ``session_id`` limits which sessions are eligible
        - ``session_id=None`` means all sessions; an empty string is treated as
          a literal session id
        - ``source`` filters summaries by descendant raw-message lineage, not by
          session-level source presence
        - mixed-source nodes may match more than one ``source`` filter
        """
        safe_query = sanitize_fts5_query(query)
        terms = extract_search_terms(safe_query)
        phrases = extract_quoted_phrases(safe_query)
        # LIKE is the fallback for text sanitization LOSES (CJK/emoji) and for a
        # query with no term left after it. A raw natural-language question is
        # NOT one of those: it sanitizes to a term form the index answers, so it
        # stays on the FTS path (F31 §3).
        # A flagged index can miss summaries without an error (same rule as MessageStore.search).
        with self._db_lock:
            assert self._conn is not None
            flagged = integrity_flagged(self._conn, build_nodes_fts_spec())
        if flagged or requires_like_fallback(query, safe_query):
            return self._search_like(query, session_id=session_id, limit=limit, sort=sort, source=source)

        order_by = _build_search_order_by(sort, "COALESCE(n.latest_at, n.created_at)")
        fetch_limit = compute_search_fetch_limit(limit, terms, phrases)
        candidate_cap = compute_search_candidate_cap(limit)
        apply_directness_adjustment = should_apply_directness_rank_adjustment(terms, phrases)
        max_rank_bonus = compute_directness_rank_bonus_upper_bound(terms, phrases) * 2e-7
        offset = 0
        scanned_rows = 0
        results: list[SummaryNode] = []
        source_match_cache: dict[int, bool] = {}
        while True:
            try:
                with self._db_lock:
                    if session_id is not None:
                        rows = self._conn.execute(
                            f"""SELECT n.*, rank as search_rank FROM nodes_fts fts
                               JOIN summary_nodes n ON n.node_id = fts.rowid
                               WHERE nodes_fts MATCH ? AND n.session_id = ?
                               ORDER BY {order_by} LIMIT ? OFFSET ?""",
                            (safe_query, session_id, fetch_limit, offset),
                        ).fetchall()
                    else:
                        rows = self._conn.execute(
                            f"""SELECT n.*, rank as search_rank FROM nodes_fts fts
                               JOIN summary_nodes n ON n.node_id = fts.rowid
                               WHERE nodes_fts MATCH ?
                               ORDER BY {order_by} LIMIT ? OFFSET ?""",
                            (safe_query, fetch_limit, offset),
                        ).fetchall()
                scanned_rows += len(rows)
            except sqlite3.Error as exc:
                logger.warning("FTS node search failed, falling back to LIKE: %s", exc)
                return self._search_like(query, session_id=session_id, limit=limit, sort=sort, source=source)

            raw_nodes = [self._row_to_node(r) for r in rows]
            for node in raw_nodes:
                if source and not self._node_matches_source(node.node_id, source, cache=source_match_cache):
                    continue
                node.search_directness = compute_directness_score(node.summary, terms, phrases)
                if apply_directness_adjustment and node.search_rank is not None:
                    rank_adjustment = max(float(node.search_directness), 0.0)
                    node.search_rank = float(node.search_rank) - (rank_adjustment * 2e-7)
                results.append(node)
            results.sort(key=lambda node: _fts_result_sort_key(node, sort))

            exhausted = len(rows) < fetch_limit or scanned_rows >= candidate_cap
            if source and not exhausted:
                offset += len(rows)
                remaining = candidate_cap - scanned_rows
                if remaining <= 0:
                    return results[:limit]
                fetch_limit = min(fetch_limit * 2, remaining)
                continue

            if exhausted or not apply_directness_adjustment or len(results) <= limit:
                return results[:limit]

            worst_visible_primary = _fts_primary_value(results[min(limit, len(results)) - 1], sort)
            last_fetched_primary = _fts_primary_value(raw_nodes[-1], sort)
            best_unseen_primary = last_fetched_primary - max_rank_bonus
            if best_unseen_primary > worst_visible_primary:
                return results[:limit]

            offset += len(rows)
            remaining = candidate_cap - scanned_rows
            if remaining <= 0:
                return results[:limit]
            fetch_limit = min(fetch_limit * 2, remaining)

    def _search_like(self, query: str, session_id: str | None = None,
                     limit: int = 20, sort: str | None = None,
                     source: str | None = None) -> List[SummaryNode]:
        # LIKE keeps every character the index cannot spell (emoji, punctuation)
        # because substring matching is the only way to find those rows.
        safe_query = sanitize_like_query(query)
        terms = extract_search_terms(safe_query)
        phrases = extract_quoted_phrases(safe_query)
        if not terms:
            return []
        fetch_limit = compute_search_fetch_limit(limit, terms, phrases)

        where: list[str] = ["summary IS NOT NULL"]
        args: list[Any] = []
        if session_id is not None:
            where.append("session_id = ?")
            args.append(session_id)
        like_clauses = []
        for term in terms:
            like_clauses.append("summary LIKE ? ESCAPE '\\'")
            args.append(f"%{escape_like(term)}%")
        where.append("(" + " OR ".join(like_clauses) + ")")
        fetch_limit = compute_like_fallback_fetch_limit(limit, terms, phrases)
        base_args = list(args)
        collapse_risky_repeats = contains_risky_fts_ascii(query)
        candidate_cap = compute_search_candidate_cap(limit)
        offset = 0
        scanned_rows = 0
        nodes: list[SummaryNode] = []
        source_match_cache: dict[int, bool] = {}
        while True:
            with self._db_lock:
                rows = self._conn.execute(
                    f"""SELECT * FROM summary_nodes
                        WHERE {' AND '.join(where)}
                        LIMIT ? OFFSET ?""",
                    [*base_args, fetch_limit, offset],
                ).fetchall()
            scanned_rows += len(rows)
            for row in rows:
                node = self._row_to_node(row)
                if source and not self._node_matches_source(node.node_id, source, cache=source_match_cache):
                    continue
                score = sum(
                    min(count_term_matches(node.summary, term), 1) if collapse_risky_repeats else count_term_matches(node.summary, term)
                    for term in terms
                )
                if score <= 0:
                    continue
                node.search_rank = -float(score)
                node.search_directness = compute_directness_score(node.summary, terms, phrases)
                nodes.append(node)

            nodes.sort(key=lambda node: _fallback_result_sort_key(node, sort))
            if not source or len(rows) < fetch_limit or scanned_rows >= candidate_cap:
                return nodes[:limit]

            offset += len(rows)
            remaining = candidate_cap - scanned_rows
            if remaining <= 0:
                return nodes[:limit]
            fetch_limit = min(fetch_limit * 2, remaining)

    # -- DAG traversal ------------------------------------------------------

    def get_source_nodes(self, node: SummaryNode) -> List[SummaryNode]:
        """Get the immediate child nodes of a summary node."""
        if node.source_type != "nodes" or not node.source_ids:
            return []
        placeholders = ",".join("?" * len(node.source_ids))
        rows = self._conn.execute(
            f"""SELECT * FROM summary_nodes
                WHERE node_id IN ({placeholders})
                ORDER BY created_at""",
            node.source_ids,
        ).fetchall()
        return [self._row_to_node(r) for r in rows]

    def source_message_ids(self, node_id: int, *, limit: int) -> List[int]:
        """Resolve a node to the store_ids of the messages underneath it.

        Walks ``source_ids`` down through nested nodes to the ``messages`` leaves,
        so a derived (depth > 0) node resolves to real rows rather than to the
        child nodes it was built from. Ordered by store_id and bounded by
        ``limit`` so a node summarizing a long session cannot flood a caller.

        A node's own summary text is generated prose and is never a citation for
        these rows; this is the lineage link, used to let the source MESSAGES be
        retrieved and cited in their own right.
        """
        if limit <= 0:
            return []
        with self._db_lock:
            rows = self._conn.execute(
                """
                WITH RECURSIVE source_walk(source_type, source_id) AS (
                    SELECT n.source_type, CAST(j.value AS INTEGER)
                    FROM summary_nodes n, json_each(n.source_ids) j
                    WHERE n.node_id = ?

                    UNION

                    SELECT child.source_type, CAST(j.value AS INTEGER)
                    FROM summary_nodes child
                    JOIN source_walk walk
                      ON walk.source_type = 'nodes'
                     AND child.node_id = walk.source_id
                    JOIN json_each(child.source_ids) j
                )
                SELECT DISTINCT m.store_id
                FROM source_walk walk
                JOIN messages m
                  ON walk.source_type = 'messages'
                 AND m.store_id = walk.source_id
                ORDER BY m.store_id
                LIMIT ?
                """,
                (node_id, limit),
            ).fetchall()
        return [int(row[0]) for row in rows]

    def _node_matches_source(
        self,
        node_id: int,
        source: str,
        *,
        cache: dict[int, bool] | None = None,
    ) -> bool:
        if not source:
            return True
        normalized_source = _normalize_source_value(source)
        if cache is not None and node_id in cache:
            return cache[node_id]
        legacy_blank_clause = _legacy_blank_source_clause("m.source")
        row = self._conn.execute(
            f"""
            WITH RECURSIVE source_walk(source_type, source_id) AS (
                SELECT n.source_type, CAST(j.value AS INTEGER)
                FROM summary_nodes n, json_each(n.source_ids) j
                WHERE n.node_id = ?

                UNION ALL

                SELECT child.source_type, CAST(j.value AS INTEGER)
                FROM summary_nodes child
                JOIN source_walk walk
                  ON walk.source_type = 'nodes'
                 AND child.node_id = walk.source_id
                JOIN json_each(child.source_ids) j
            )
            SELECT 1
            FROM source_walk walk
            JOIN messages m
              ON walk.source_type = 'messages'
             AND m.store_id = walk.source_id
            WHERE CASE
                    WHEN ? = ? THEN (m.source = ? OR {legacy_blank_clause})
                    ELSE m.source = ?
                  END
            LIMIT 1
            """,
            (node_id, normalized_source, _UNKNOWN_SOURCE, normalized_source, normalized_source),
        ).fetchone()
        matched = row is not None
        if cache is not None:
            cache[node_id] = matched
        return matched

    def get_source_time_window(self, node_ids: List[int]) -> tuple[float | None, float | None]:
        if not node_ids:
            return None, None
        placeholders = ",".join("?" * len(node_ids))
        with self._db_lock:
            row = self._conn.execute(
                f"""SELECT
                        MIN(COALESCE(earliest_at, created_at)),
                        MAX(COALESCE(latest_at, created_at))
                    FROM summary_nodes
                    WHERE node_id IN ({placeholders})""",
                node_ids,
            ).fetchone()
        if not row:
            return None, None
        return row[0], row[1]

    def describe_subtree(self, node_id: int) -> Dict[str, Any]:
        """Return metadata about a node's subtree without loading content."""
        node = self.get_node(node_id)
        if not node:
            return {"error": f"Node {node_id} not found"}

        children = []
        if node.source_type == "nodes":
            for child_node in self.get_source_nodes(node):
                children.append({
                    "node_id": child_node.node_id,
                    "depth": child_node.depth,
                    "token_count": child_node.token_count,
                    "source_token_count": child_node.source_token_count,
                    "expand_hint": child_node.expand_hint,
                })

        return {
            "node_id": node.node_id,
            "depth": node.depth,
            "token_count": node.token_count,
            "source_token_count": node.source_token_count,
            "source_type": node.source_type,
            "num_sources": len(node.source_ids),
            "earliest_at": node.earliest_at,
            "latest_at": node.latest_at,
            "expand_hint": node.expand_hint,
            "children": children,
        }

    # -- Helpers ------------------------------------------------------------

    def _row_to_node(self, row) -> SummaryNode:
        return SummaryNode(
            node_id=row[0],
            session_id=row[1],
            depth=row[2],
            summary=row[3],
            token_count=row[4],
            source_token_count=row[5],
            source_ids=json.loads(row[6]) if row[6] else [],
            source_type=row[7],
            created_at=row[8],
            earliest_at=row[9],
            latest_at=row[10],
            expand_hint=row[11] or "",
            search_rank=row[12] if len(row) > 12 else None,
        )

    def close(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn:
            try:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass
            conn.close()
            self._conn = None

    def __del__(self) -> None:  # pragma: no cover - defensive resource cleanup
        try:
            self.close()
        except Exception:
            pass


def delete_messages_in_steps(engine, session_ids: set[str], budget_s: float, still_deleted) -> bool:
    """Delete these chats' messages, in writes of about ``moved_rows.STEP_S`` -> whether none is left. One write held
    the lock on ``lcm.db`` for over 4 s with 400,000 of them. Each write notes the ids it took, which is all that
    ``command._delete_clean_candidates_atomically`` needs to know afterwards whose a summary is, also when it runs much later."""
    conn = engine._store.connection

    def delete_some(session_id: str, limit: int) -> int:
        store_ids = [row[0] for row in conn.execute(
            "SELECT store_id FROM messages WHERE session_id = ? ORDER BY store_id LIMIT ?", (session_id, limit))]
        conn.execute("DELETE FROM messages WHERE store_id IN (SELECT value FROM json_each(?))", (json.dumps(store_ids),))
        engine._archive_chunks_for_messages(store_ids, connection=conn)
        SummaryDAG.note_deleted_messages(conn, store_ids)
        return len(store_ids)
    return delete_in_steps(conn, "messages", session_ids, budget_s, still_deleted, delete_some)
