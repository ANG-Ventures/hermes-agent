"""Read-only view of a card's rows moved off the board into ``kanban-archive.db``.

The fleet retention job (hermes-home ``scripts/kanban-events-retention.py`` rule R8, t_d1b5fc83)
moves the comments and runs of done/archived cards completed more than 7 days ago (2 on a board under the Linear checkpoint) from
``kanban.db`` into ``kanban-archive.db`` beside it. It keeps the ``tasks`` row. The archive
tables use the live table names and columns, plus ``moved_at``. ``kanban show`` (CLI and the
``kanban_show`` tool) lists them labelled archived; the worker context (prior attempts, parent
handoffs, comment thread) and the PR -> card lookup (``kanban_pr_owner.pr_cards``) merge them in,
live first (t_589fb988). Rule R12 moves the long ``body`` and ``result`` of the same cards to table ``task_text``
and leaves a stub on the card; ``whole_text`` puts the original back in what ``kanban_db.get_task`` returns.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable

_log = logging.getLogger(__name__)
ARCHIVE_NAME = "kanban-archive.db"
MOVED_TABLE = "kanban_comments_moved"   # on the board: what kanban_comment_archive moved here, per card
_COMMENT_COLS = ("id", "author", "body", "created_at", "run_id")
_RUN_COLS = ("id", "profile", "status", "outcome", "summary", "error", "started_at", "ended_at")


def link_beside(board: str, copy: Path) -> None:
    """Give a scratch ``copy`` of the file ``board`` its archive, to read moved comments from; never written."""
    with contextlib.suppress(OSError):
        copy.with_name(ARCHIVE_NAME).symlink_to(Path(board).resolve(strict=True).with_name(ARCHIVE_NAME))


# --- exact rows -------------------------------------------------------------------------------------------------------
def _exact(raw: bytes) -> Any:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


def exact_rows(conn: sqlite3.Connection, sql: str, params: Iterable = ()) -> list[dict]:
    """The rows as stored. A board connection reads undecodable text with U+FFFD in it; here such a cell is ``bytes``."""
    was, conn.text_factory = conn.text_factory, _exact
    try:
        cur = conn.execute(sql, tuple(params))
        names = [d[0] for d in cur.description]
        return [dict(zip(names, tuple(row))) for row in cur.fetchall()]
    finally:
        conn.text_factory = was


def known(row: dict) -> dict:
    """Without its NULLs: a column added to either file later changes nothing."""
    return {k: v for k, v in row.items() if v is not None}


def digest(rows: Iterable[dict]) -> str:
    return hashlib.sha256(json.dumps([known(r) for r in sorted(rows, key=lambda r: r["id"])], sort_keys=True,
                                     default=bytes.hex).encode("ascii")).hexdigest()


def archived_comments(arch: sqlite3.Connection, ids: list[int]) -> dict[int, dict]:
    """The comments ``ids`` the archive has, by id, as they were on the board."""
    if not ids or not arch.execute("PRAGMA table_info(task_comments)").fetchone():
        return {}
    rows = exact_rows(arch, "SELECT * FROM task_comments WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))
    for row in rows:
        row.pop("moved_at", None)
    return {row["id"]: row for row in rows}


def _not_as_moved(conn: sqlite3.Connection, arch: sqlite3.Connection | None, task_id: str, live_ids) -> str:
    """What is wrong when the archive (None: there is no file) does not hold the comments ``kanban_comment_archive`` moved
    of this card as they were; '' when it does, or when the caller read them live."""
    if not conn.execute("SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = ?", (MOVED_TABLE,)).fetchone():
        return ""
    row = conn.execute(f"SELECT ids, sha256 FROM main.{MOVED_TABLE} WHERE task_id = ?", (task_id,)).fetchone()
    ids = json.loads(row[0]) if row else []
    if set(ids) <= set(live_ids) or arch is not None and digest(archived_comments(arch, ids).values()) == row[1]:
        return ""
    return "the %d moved comment(s) of %s are not in %s as they were" % (len(ids), task_id, ARCHIVE_NAME)


def _archive_path(conn: sqlite3.Connection) -> Path | None:
    for _seq, name, path in conn.execute("PRAGMA database_list"):
        if name == "main" and path:
            return Path(path).parent / ARCHIVE_NAME
    return None


_TIMEOUT_S = 5.0


def _rows(arch: sqlite3.Connection, table: str, cols: tuple, task_id: str, order: str,
          where: str = "", params: tuple = ()) -> list[dict[str, Any]]:
    have = {r[1] for r in arch.execute("PRAGMA table_info(%s)" % table)}
    if not have:
        return []
    sel = ", ".join(c if c in have else "NULL AS %s" % c for c in cols)
    cur = arch.execute("SELECT %s FROM %s WHERE task_id = ?%s ORDER BY %s" % (sel, table, where, order),
                       (task_id, *params))
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def archived_rows(conn: sqlite3.Connection, task_id: str, *, state_type: str | None = None,
                  state_name: str | None = None, live_comment_ids=(), live_run_ids=()) -> dict[str, Any]:
    """``{"comments": [...], "runs": [...]}`` from the board's archive file, empty when there is none.

    ``state_type``/``state_name`` filter the runs exactly like ``kanban_db.list_runs``. An archive that
    exists but cannot be read (locked, corrupt) adds ``"error": "<sqlite3 error class>: <message>"``
    so a failed read never looks like a card with no archived history.

    Call this AFTER reading the live comments and runs, and pass their ids (t_f06682ef). R8 commits the
    archive before it deletes the live rows, so a move that lands between the two reads leaves a row in
    both, never in neither; an archived row whose id is live is dropped here so it is not listed twice."""
    if (state_type is None) ^ (state_name is None):
        raise ValueError("state_type and state_name must both be set or both omitted")
    if state_type is not None and state_type not in ("status", "outcome"):
        raise ValueError("state_type must be 'status' or 'outcome'")
    path = _archive_path(conn)
    if path is None or not path.exists():   # only MISSING is absent; a dir/non-file must fail (t_78dbef10)
        wrong = _not_as_moved(conn, None, task_id, live_comment_ids)
        return {"comments": [], "runs": [], **({"error": wrong} if wrong else {})}
    run_where, run_params = ("", ()) if state_type is None else (" AND %s = ?" % state_type, (state_name,))
    arch = None
    try:
        arch = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=_TIMEOUT_S)
        live_c, live_r = set(live_comment_ids), set(live_run_ids)
        wrong = _not_as_moved(conn, arch, task_id, live_c)
        # a card whose moved comments are not as they were shows none of the archive's, like one whose file is missing
        return {"comments": [] if wrong else [c for c in _rows(arch, "task_comments", _COMMENT_COLS, task_id,
                                                               "created_at, id") if c["id"] not in live_c],
                **({"error": wrong} if wrong else {}),
                "runs": [r for r in _rows(arch, "task_runs", _RUN_COLS, task_id, "started_at, id", run_where,
                                          run_params) if r["id"] not in live_r]}
    except sqlite3.Error as exc:
        return {"comments": [], "runs": [], "error": "%s: %s" % (type(exc).__name__, exc)}
    finally:
        if arch is not None:
            arch.close()


class ArchiveUnreadable(RuntimeError):
    """``kanban-archive.db`` exists but could not be read; the caller must not render less history."""


def _connect_ro(conn: sqlite3.Connection) -> sqlite3.Connection | None:
    path = _archive_path(conn)
    if path is None or not path.exists():   # only MISSING is absent; a dir/non-file must fail (t_78dbef10)
        return None
    try:
        return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=_TIMEOUT_S)
    except sqlite3.Error as exc:
        raise ArchiveUnreadable("%s: %s: %s" % (ARCHIVE_NAME, type(exc).__name__, exc)) from exc


def full_rows(conn: sqlite3.Connection, table: str, task_id: str, *, live_ids=()) -> list[dict[str, Any]]:
    """Archived ``table`` rows of ``task_id`` with the LIVE table's columns (NULL where the archive lacks one).

    For readers that build ``Run``/``Comment`` objects from archived rows (worker context, t_589fb988). Read
    live first and pass the live ids: an archived row whose id is still live is dropped, so the live copy
    always wins. No archive file / no such table = ``[]``; an unreadable archive raises ``ArchiveUnreadable``."""
    live = set(live_ids)
    arch = _connect_ro(conn)
    try:
        if table == "task_comments" and (wrong := _not_as_moved(conn, arch, task_id, live)):
            raise ArchiveUnreadable(wrong)
        if arch is None:
            return []
        have = {r[1] for r in arch.execute("PRAGMA table_info(%s)" % table)}
        if not have:
            return []
        cols = [r[1] for r in conn.execute("PRAGMA main.table_info(%s)" % table)]
        sel = ", ".join(c if c in have else "NULL AS %s" % c for c in cols)
        return [row for row in (dict(zip(cols, r)) for r in arch.execute(
            "SELECT %s FROM %s WHERE task_id = ? ORDER BY id" % (sel, table), (task_id,)))
            if row.get("id") not in live]
    except sqlite3.Error as exc:
        raise ArchiveUnreadable("%s: %s: %s" % (ARCHIVE_NAME, type(exc).__name__, exc)) from exc
    finally:
        if arch is not None:
            arch.close()


def runs_with_archive(conn: sqlite3.Connection, task_id: str) -> list:
    """``kanban_db.list_runs(conn, task_id)`` plus the card's archived runs, in start order, deduped by id."""
    from hermes_cli import kanban_db as kb

    live = kb.list_runs(conn, task_id)
    runs = live + [kb.Run.from_row(r) for r in full_rows(conn, "task_runs", task_id,
                                                          live_ids=[r.id for r in live])]
    return sorted(runs, key=lambda r: (r.started_at, r.id))


def comments_with_archive(conn: sqlite3.Connection, task_id: str) -> list:
    """``kanban_db.list_comments(conn, task_id)`` plus the card's archived comments, oldest first, deduped by id."""
    from hermes_cli import kanban_db as kb

    live = kb.list_comments(conn, task_id)
    comments = live + kb.comments_from_rows(conn, full_rows(conn, "task_comments", task_id,
                                                            live_ids=[c.id for c in live]))
    return sorted(comments, key=lambda c: (c.created_at, c.id))


def newest_run(conn: sqlite3.Connection, task_id: str, having: str) -> dict[str, Any] | None:
    """The card's newest run whose column ``having`` is set: from the board, else from the archive. None: it has none."""
    rows = exact_rows(conn, f"SELECT * FROM main.task_runs WHERE task_id = ? AND {having} IS NOT NULL ORDER BY id DESC LIMIT 1",
                      (task_id,))
    if rows:
        return rows[0]
    live = [r[0] for r in conn.execute("SELECT id FROM main.task_runs WHERE task_id = ?", (task_id,))]
    return next((r for r in reversed(full_rows(conn, "task_runs", task_id, live_ids=live)) if r.get(having) is not None), None)


def run_metadatas(conn: sqlite3.Connection, task_id: str) -> list:
    """Every non-NULL ``task_runs.metadata`` of the card, live rows first, then archived rows not live."""
    live = conn.execute("SELECT id, metadata FROM task_runs WHERE task_id = ?", (task_id,)).fetchall()
    out = [r[1] for r in live if r[1] is not None]
    out += [r["metadata"] for r in full_rows(conn, "task_runs", task_id, live_ids=[r[0] for r in live])
            if r.get("metadata") is not None]
    return out


# The PR fields of a run's metadata (kanban_pr_owner._META_KEYS), as hermes-home ``kanban-events-retention.py``
# indexes them. Keep the expression byte-equal to that index's: with another one the answer is the same, but sqlite
# reads every archived run to get it.
PR_INDEX = "idx_task_runs_pr"
PR_EXPR = ("CASE WHEN json_valid(metadata) THEN coalesce(json_extract(metadata,'$.pr_url'),'')||' '||"
           "coalesce(json_extract(metadata,'$.pr_urls'),'')||' '||coalesce(json_extract(metadata,'$.pr'),'') "
           "ELSE metadata END")


def task_ids_with_run_metadata_like(conn: sqlite3.Connection, repo: str, n: int) -> set:
    """Task ids with an ARCHIVED run whose metadata may name PR ``repo#n`` (PR -> card lookup, t_589fb988).

    A superset: the caller still checks each card. ``PR_INDEX`` holds only the PR fields (4 MB beside 700 MB of
    archive), so it is asked loosely: the repo, and the number bare or qualified, because a bare ``#n`` resolves
    against the repo its own text names. An archive without the index is scanned whole for the qualified spellings,
    about 1 s of CPU per lookup."""
    arch = _connect_ro(conn)
    if arch is None:
        return set()
    try:
        have = {r[1] for r in arch.execute("PRAGMA table_info(task_runs)")}
        if not {"task_id", "metadata"} <= have:
            return set()
        indexed = "INDEXED BY {0} WHERE metadata IS NOT NULL AND {1} LIKE ? AND ({1} LIKE ? OR {1} LIKE ?)"
        for where, params in (
            (indexed.format(PR_INDEX, PR_EXPR), (f"%{repo}%", f"%#{n}%", f"%pull/{n}%")),
            ("WHERE metadata LIKE ? OR metadata LIKE ?", (f"%{repo}#{n}%", f"%{repo}/pull/{n}%")),
        ):
            try:
                return {r[0] for r in arch.execute("SELECT DISTINCT task_id FROM task_runs " + where, params)}
            except sqlite3.OperationalError as exc:   # no such index, one that lacks rows, no JSON functions: scan
                if PR_INDEX not in where or not re.search("no such index|no query solution|function", str(exc)):
                    raise
        return set()
    except sqlite3.Error as exc:
        raise ArchiveUnreadable("%s: %s: %s" % (ARCHIVE_NAME, type(exc).__name__, exc)) from exc
    finally:
        arch.close()


def whole_text(conn: sqlite3.Connection, task: Any) -> Any:
    """``task`` with a ``body``/``result`` that is exactly the stub R12 left replaced by the original.

    An edited stub is the live text and stays. So does a stub whose archive cannot be read: it names the file."""
    stubs = {col: text for col in ("body", "result")
             if isinstance(text := getattr(task, col), str) and " chars moved to " + ARCHIVE_NAME in text}
    if not stubs:
        return task
    try:
        arch = _connect_ro(conn)
        if arch is None:
            return task
        with contextlib.closing(arch):
            for col, stub in stubs.items():
                row = arch.execute("SELECT text FROM task_text WHERE task_id = ? AND col = ? AND stub_sha256 = ?",
                                   (task.id, col, hashlib.sha256(stub.encode("utf-8")).hexdigest())).fetchone()
                if row:
                    setattr(task, col, row[0])
    except (sqlite3.Error, ArchiveUnreadable) as exc:
        _log.warning("card %s: moved text not read from %s: %s", task.id, ARCHIVE_NAME, exc)
    return task


def present(archived: dict) -> bool:
    return bool(archived.get("comments") or archived.get("runs") or archived.get("error"))


def text_lines(archived: dict, fmt_ts) -> list[str]:
    """The ``kanban show`` text block; every line says archived."""
    out = []
    if archived.get("error"):
        out += ["", "archived history unreadable: %s (%s)" % (archived["error"], ARCHIVE_NAME)]
    if archived.get("comments"):
        out += ["", "Archived comments (%d, %s):" % (len(archived["comments"]), ARCHIVE_NAME)]
        out += ["  [%s] [archived] %s: %s" % (fmt_ts(c["created_at"]), c["author"], c["body"])
                for c in archived["comments"]]
    if archived.get("runs"):
        out += ["", "Archived runs (%d, %s):" % (len(archived["runs"]), ARCHIVE_NAME)]
        for r in archived["runs"]:
            out.append("  #%-3s %-12s @%s  %s  [archived]" % (r["id"], r["outcome"] or r["status"] or "-",
                                                             r["profile"] or "-", fmt_ts(r["started_at"])))
            if r["summary"]:
                out.append("        → %s" % r["summary"].splitlines()[0][:160])
    return out
