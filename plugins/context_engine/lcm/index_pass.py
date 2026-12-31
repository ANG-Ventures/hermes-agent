"""Once a week at most: the words of deleted chats leave the search indexes of ``lcm.db`` (fork-only; t_96bc3f1e).

An FTS5 delete only adds a marker; the words of the row stay in the index, in order, until a merge has read both. The
host's stepped merge (``persistence_assembly.scrub_side_index``) does that. It writes the indexes about five times over,
40 GB for the largest store of the fleet, so the owner's ruling is one pass a week and not one per delete
(2026-12-30). Pages that SQLite frees are not overwritten: they keep their text until they are used again.

A merge step cannot end inside a word, so the commonest word of an index sets the longest hold of the write lock. An
index whose commonest word is over a limit is left out of that week's pass, and its words of deleted chats stay.

Marks in ``metadata``: a delete sets ``INDEX_SCRUB_DUE`` in its own transaction, and the host's merge keeps its place
under ``INDEX_SCRUB_PASS``. ``_LEFT_OUT`` names the indexes that the last pass left out, for the next one to look at.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Collection
from contextlib import closing
from pathlib import Path

from .sqlite_util import guard_connection

logger = logging.getLogger(__name__)

#: From the start of one pass to the start of the next.
PASS_EVERY_S = 7 * 86400.0
INDEX_SCRUB_DUE = "fts.scrub.due.v1"
INDEX_SCRUB_PASS = "fts.scrub.pass.v1"
#: When the last pass began.
_BEGAN_AT = "fts.scrub.began_at.v1"
_LEFT_OUT = "fts.scrub.left_out.v1"
#: What FTS5 fills of an index page.
_PAGE_BYTES = 4050
_PUT = "INSERT INTO metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value"


def mark_index_scrub_due(conn: sqlite3.Connection) -> None:
    """In the transaction that deletes rows of chats a user deleted."""
    conn.execute(_PUT, (INDEX_SCRUB_DUE, uuid.uuid4().hex))


def _get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _open(store_path: Path):
    return closing(guard_connection(sqlite3.connect(f"{store_path.as_uri()}?mode=rw", uri=True, timeout=1.0,
                                                    isolation_level=None, check_same_thread=False)))


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _runs_now(conn: sqlite3.Connection) -> bool:
    """A pass is open, or one is due and the last one began a week ago."""
    if _get(conn, INDEX_SCRUB_DUE) is None and _get(conn, _LEFT_OUT) is None:
        return False
    since = time.time() - float(_get(conn, _BEGAN_AT) or 0.0)
    return _get(conn, INDEX_SCRUB_PASS) is not None or not 0 <= since < PASS_EVERY_S


def longest_word_bytes(conn: sqlite3.Connection, table: str) -> int:
    """About how much of the index *table* its commonest word takes once all segments are one; too much, never too little.

    ``<table>_idx`` has the first term of each page on which one begins, cut short. So a word that fills pages is a gap
    in the page numbers, and lies between the terms at both ends of it. Gaps of several segments whose terms overlap can
    be of one word, and count together."""
    gaps = conn.execute(
        f"""SELECT term, next_term, next_page - page FROM (
                SELECT term, pgno >> 1 AS page, LEAD(term) OVER w AS next_term, COALESCE(LEAD(pgno >> 1) OVER w,
                    (SELECT MAX(id) - (i.segid << 37) + 1 FROM {table}_data
                     WHERE id BETWEEN (i.segid << 37) + 1 AND (i.segid << 37) + (1 << 31) - 1)) AS next_page
                FROM {table}_idx AS i WINDOW w AS (PARTITION BY segid ORDER BY term))
            WHERE next_page - page > 1""")
    edges = []
    for term, next_term, pages in gaps:
        edges.append((False, term, pages))
        edges.append((next_term is None, next_term or b"", -pages))
    edges.sort()  # at one term the gaps that end there, which are negative, come first
    most = now = 0
    for _is_last, _term, pages in edges:
        now += pages
        most = max(most, now)
    return most * _PAGE_BYTES


def _begin(conn: sqlite3.Connection, left_out: Collection[str]) -> None:
    """In the first write of a pass, or the only one when it leaves every index out."""
    conn.execute(_PUT, (_BEGAN_AT, str(time.time())))
    if _get(conn, INDEX_SCRUB_DUE) is None:  # the last pass answered it for the other index
        mark_index_scrub_due(conn)
    if left_out:
        conn.execute(_PUT, (_LEFT_OUT, json.dumps(sorted(left_out))))
    else:
        conn.execute("DELETE FROM metadata WHERE key = ?", (_LEFT_OUT,))


def clear_index(store_path: Path, budget_s: float, max_word_bytes: float) -> None:
    """Go on with this week's pass for about *budget_s* seconds, or begin it, without the indexes whose commonest word is
    over *max_word_bytes*. A few reads when there is none."""
    store_path = store_path.absolute()  # LCM_DATABASE_PATH can be relative, and the merge opens the file as a URI
    if not store_path.exists():
        return
    with _open(store_path) as conn:
        if "metadata" not in _tables(conn) or not _runs_now(conn):
            return
        from persistence_assembly import scrub_side_index

        from .dag import build_nodes_fts_spec
        from .db_bootstrap import configure_connection, integrity_flagged
        from .fts_rebuild import rebuild_is_running
        from .store import build_message_fts_spec

        specs = (build_message_fts_spec(), build_nodes_fts_spec())

        def must_wait(step: sqlite3.Connection) -> bool:
            # A damaged index is rebuilt from the rows that are left, and so is one that is being rebuilt.
            return any(integrity_flagged(step, spec) or rebuild_is_running(step, spec) for spec in specs)

        left_out: dict[str, int] = {}
        if _get(conn, INDEX_SCRUB_PASS) is None:
            if must_wait(conn):
                return
            sizes = {spec.table_name: longest_word_bytes(conn, spec.table_name) for spec in specs}
            left_out = {table: size for table, size in sizes.items() if size > max_word_bytes}
        merged = {spec.table_name: spec.indexed_column for spec in specs if spec.table_name not in left_out}

        def go_on(step: sqlite3.Connection) -> bool:
            if not _runs_now(step) or must_wait(step):  # it is done, or another process has done it
                return False
            if _get(step, INDEX_SCRUB_PASS) is None:
                _begin(step, left_out)
                for table, size in left_out.items():
                    logger.warning("LCM leaves the words of deleted sessions in the search index %s of %s this week: its "
                                   "commonest word takes up to %.1f MB, over the limit of %.1f MB "
                                   "(lcm.weekly_cleanup_max_word_mb), and merging it would hold up every other write",
                                   table, store_path, size / 1e6, max_word_bytes / 1e6)
                if merged:
                    logger.info("LCM begins to take the words of deleted sessions out of the search indexes of %s", store_path)
            return bool(merged)

        configure_connection(conn)
        scrub_side_index(conn, store_path, merged, "metadata", budget_s, go_on)
        if merged and not _runs_now(conn):
            kept = json.loads(_get(conn, _LEFT_OUT) or "[]")
            logger.info("LCM has taken the words of deleted sessions out of the search indexes of %s%s", store_path,
                        f", except {', '.join(kept)}" if kept else "")


def held_sessions(store_path: Path, session_ids: Collection[str]) -> set[str]:
    """Those of these deleted chats that still have rows in ``lcm.db`` or ``lcm-archive.db``. One whose only rows are
    summaries that also cover a living chat is not named. The first time it is asked about any, it makes a pass over the
    indexes due: a chat deleted before this pass existed left no mark."""
    from .moved_rows import moved_rows

    store_path = store_path.absolute()
    asked = json.dumps(sorted(session_ids))
    held: set[str] = set()
    with moved_rows(store_path) as moved:
        held.update(moved.sessions_among(asked))
    if not store_path.exists():
        return held
    with _open(store_path) as conn:
        there = _tables(conn)
        for table in ("messages", "summary_nodes"):
            if table in there:
                but = " AND value NOT IN (SELECT session_id FROM lcm_deleted_chats)" \
                    if table == "summary_nodes" and "lcm_deleted_chats" in there else ""
                held.update(row[0] for row in conn.execute(
                    f"SELECT value FROM json_each(?) WHERE EXISTS (SELECT 1 FROM {table} WHERE session_id = value){but}",
                    (asked,)))
        if "metadata" in there and _get(conn, _BEGAN_AT) is None and _get(conn, INDEX_SCRUB_DUE) is None:
            mark_index_scrub_due(conn)
    return held
