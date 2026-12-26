"""One session's LCM data, out of one computer's ``lcm.db`` and into another's (fork-only; t_bd6e93fb).

The fabric's session move calls it (``fabric/sync/pull.py``). Why it is needed: the summary
text in a moved session's live rows is scaffolding to the engine, which rebuilds it from the tree at each compaction.
Without the tree, the first compaction on the new computer drops every earlier summary.

``store_id`` and ``node_id`` are counters of one ``lcm.db``, so an import gives every row a new number and rewrites the
links between them. The new numbers keep the old order (the frontier compares them) and start above both the target's
counter and the session's own old numbers, so an old number never names a different node of the same session. They are
packed without gaps: keeping the gaps would multiply the counter each time a computer's sessions are moved together.

Not carried: rows the weekly retention job put in ``lcm-archive.db`` (the expand tools cannot read them on the old
computer either), and data the engine derives again (embeddings, rollups, telemetry).
"""
from __future__ import annotations

import json
import re
import sqlite3
from bisect import bisect_right
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .externalize import _write_externalized_payload
from .ingest_protection import extract_all_externalized_payload_refs
from .sqlite_util import GuardedConnection, connect_read, guard_connection
from .storage_security import AEAD_PREFIX

_FRONTIERS = ("current_frontier_store_id", "last_finalized_frontier_store_id")


def _rows(conn: GuardedConnection, sql: str, *args: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, args)]


def export_session_tree(db_path: str | Path, payload_dir: str | Path, session_id: str) -> dict[str, Any] | None:
    """The session's message rows, summary nodes, lifecycle row and payload files as one JSON value, read in one
    snapshot. ``None`` for a session with no summary node: the new computer stores its live rows again by itself."""
    with closing(guard_connection(connect_read(f"file:{Path(db_path)}?mode=ro", uri=True))) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        nodes = _rows(conn, "SELECT * FROM summary_nodes WHERE session_id = ? ORDER BY node_id", session_id)
        if not nodes:
            return None
        messages = _rows(conn, "SELECT * FROM messages WHERE session_id = ? ORDER BY store_id", session_id)
        lifecycle = _rows(conn, "SELECT * FROM lcm_lifecycle_state WHERE current_session_id = ?", session_id)
    files: dict[str, Any] = {}
    for row in messages:
        if (row["content"] or "").startswith(AEAD_PREFIX):
            raise ValueError(f"session {session_id}: its rows are encrypted with this home's key")
        if row.get("search_content") == row["content"]:
            row.pop("search_content", None)  # the insert trigger fills it in again
        for ref in extract_all_externalized_payload_refs(f"{row['content'] or ''}\n{row['tool_calls'] or ''}"):
            path = Path(payload_dir) / ref
            if ref not in files and path.is_file():
                files[ref] = json.loads(path.read_text(encoding="utf-8-sig"))
    return {"v": 1, "session_id": session_id, "messages": messages, "nodes": nodes,
            "lifecycle": lifecycle[0] if lifecycle else None, "files": files}


def _new_ids(conn: GuardedConnection, table: str, old_ids: Iterable[int]) -> dict[int, int]:
    old = sorted(set(old_ids))
    counter = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone()
    base = max(counter[0] if counter else 0, old[-1] if old else 0)
    return {old_id: base + n for n, old_id in enumerate(old, 1)}


def _insert(conn: GuardedConnection, table: str, rows: list[dict[str, Any]]) -> None:
    """Columns this store lacks are dropped, as ``import_moved_session`` does for state.db."""
    known = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for row in rows:
        columns = [name for name in row if name in known]
        conn.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                     [row[name] for name in columns])


def make_store(home: Path) -> None:
    """*home*'s ``lcm.db``, made as the engine makes it when it first opens it: a pulled tree needs its tables."""
    from .config import LCMConfig       # the engine imports this module's neighbours: not at import time
    from .engine import LCMEngine
    LCMEngine(config=LCMConfig(database_path=str(home / "lcm.db")), hermes_home=str(home))


def import_session_tree(db_path: str | Path, payload_dir: str | Path, payload: dict[str, Any], *,
                        then: Optional[Callable[[dict[int, int]], None]] = None) -> dict[int, int]:
    """Make *payload* this store's whole record of its session, in one transaction, replacing what an earlier stay
    left here. Call it before the engine binds the session, on an ``lcm.db`` the engine has opened once (it creates
    the tables). Returns old number -> new number for the nodes the live summary text names. *then* is called with
    that answer before the commit: the caller writes the rows that name the new numbers there, and when it raises
    this store keeps the tree it had."""
    session_id, messages, nodes = payload["session_id"], payload["messages"], payload["nodes"]
    folder = Path(payload_dir)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for ref, content in payload["files"].items():  # files first: a crash leaves a spare file, never a dead reference
        if Path(ref).name != ref or not ref.endswith(".json"):
            raise ValueError(f"not a payload file name: {ref!r}")
        if not (folder / ref).exists():
            _write_externalized_payload(folder / ref, content)
    sources = {node["node_id"]: json.loads(node["source_ids"]) for node in nodes}
    of_nodes = {node["node_id"] for node in nodes if node["source_type"] == "nodes"}
    below = {i for n in of_nodes for i in sources[n]}
    with closing(guard_connection(sqlite3.connect(db_path, timeout=30, isolation_level=None))) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table in ("messages", "summary_nodes"):
                conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (session_id,))
            # A source whose row was archived on the old computer still gets a number, so the counts stay the same.
            store = _new_ids(conn, "messages", [row["store_id"] for row in messages] + [
                i for node_id, ids in sources.items() if node_id not in of_nodes for i in ids])
            node = _new_ids(conn, "summary_nodes", list(sources) + [i for n in of_nodes for i in sources[n]])
            _insert(conn, "messages", [{**row, "store_id": store[row["store_id"]]} for row in messages])
            _insert(conn, "summary_nodes", [{
                **row, "node_id": node[row["node_id"]],
                "source_ids": json.dumps([(node if row["node_id"] in of_nodes else store)[i]
                                          for i in sources[row["node_id"]]])} for row in nodes])
            if payload["lifecycle"]:
                _import_lifecycle(conn, payload["lifecycle"], store)
            numbers = {old: node[old] for old in sources if old not in below}
            if then is not None:
                then(numbers)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return numbers


#: The heading the engine gives each summary in the live text (``engine.py``, where the summary message is built).
_HEADING = re.compile(r"((?:\A\n*|\n\n---\n\n)\[[^\[\]\n]* Summary \(d\d+, node )(\d+)(\)\]\n)")


def renumber_live_summaries(rows: list[dict[str, Any]], numbers: dict[int, int]) -> list[dict[str, Any]]:
    """*rows* (the state.db rows of the moved session) with the node numbers in the summary headings of the live
    ones replaced by *numbers*, ``import_session_tree``'s answer. The agent reads those headings and passes the
    number to ``lcm_expand``, which knows only this store's. A number that is not in *numbers* stays. Only a row the
    engine built is touched (a heading at the start of a line where one of its parts begins, and the expand hint): a
    row that quotes one further down, or indented, stays."""
    def new(found: re.Match[str]) -> str:
        return f"{found[1]}{numbers.get(int(found[2]), found[2])}{found[3]}"
    return [{**row, "content": _HEADING.sub(new, row["content"])}
            if row.get("active", 1) and isinstance(row.get("content"), str)
            and "[Expand for details:" in row["content"] else row for row in rows]


def _import_lifecycle(conn: GuardedConnection, row: dict[str, Any], store: dict[int, int]) -> None:
    old = sorted(store)

    def moved(frontier: int) -> int:
        """The new number of the last row at or below *frontier*."""
        at = bisect_right(old, frontier or 0)
        return store[old[at - 1]] if at else 0

    # A later session of the same conversation may already be bound here; its row stays.
    conn.execute("DELETE FROM lcm_lifecycle_state WHERE current_session_id = ? "
                 "OR (conversation_id = ? AND current_session_id IS NULL)",
                 (row["current_session_id"], row["conversation_id"]))
    if conn.execute("SELECT 1 FROM lcm_lifecycle_state WHERE conversation_id = ?",
                    (row["conversation_id"],)).fetchone() is None:
        _insert(conn, "lcm_lifecycle_state", [{**row, **{name: moved(row[name]) for name in _FRONTIERS}}])
