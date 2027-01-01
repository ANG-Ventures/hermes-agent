"""What the dashboard's board view reads: which cards it shows, and their diagnostics."""
from __future__ import annotations

import re
import sqlite3
import time
from functools import partial
from typing import Iterator, Optional

from hermes_cli import kanban_archive_read as kar
from hermes_cli import kanban_db
from hermes_cli import kanban_diagnostics as kd

#: Done cards on a first load. A busy board finishes 400-800 cards a day, so 200 is the last several hours;
#: at ~1.5 KB a card it is ~0.3 MB. Older ones come with "show more" (a larger ``done_limit``) or a search.
DONE_LIMIT = 200
#: The rollups bind one SQL variable per card and SQLite's stock limit is 32,766.
DONE_LIMIT_MAX = 20_000

#: Unbounded text a board card does not draw, so the board does not read it. GET /tasks/:id carries all of it.
DETAIL_ONLY_FIELDS = ("body", "result", "last_failure_error")
#: What the diagnostic rules read: the event kinds whose payload they open, and the columns of a card and of a run.
#: The rest of a card's history is only counted and dated, and on a busy board it is megabytes.
#: ``test_kanban_board_diagnostics_read`` holds what follows against the rules.
RULE_PAYLOAD_KINDS = ("blocked", "claim_rejected", "completion_blocked_hallucination", "gave_up", "respawn_guarded",
                      "spawned", "suspected_hallucinated_references", "worker_bound")
RULE_CARD_COLUMNS = ("id, status, assignee, created_at, started_at, claim_lock, claim_expires, worker_pid, worker_started_at, "
                     "last_heartbeat_at, current_run_id, consecutive_failures, last_failure_error")
RULE_RUN_COLUMNS = "id, task_id, outcome, CASE WHEN outcome = 'crashed' THEN error END AS error"
#: Cards whose history the rules always read. On any other card the rules need its events only after one of
#: :data:`RULE_TRIGGER_KINDS`, or a ``blocked`` inside the block-cycle window, so most of the board is not looked up.
RULE_EVENT_STATUSES = frozenset({"ready", "running", "review", "blocked"})
RULE_TRIGGER_KINDS = ("completion_blocked_hallucination", "gave_up", "suspected_hallucinated_references")

# Newest completion first. A writer that bypassed complete_task can leave text: an ISO stamp sorts by its time,
# anything else last (the sort in the dashboard's get_board orders the chosen cards the same way).
_COMPLETED_KEY = ("CASE WHEN typeof(completed_at) IN ('integer', 'real') THEN completed_at "
                  "ELSE CAST(strftime('%s', completed_at) AS INTEGER) END")


def card_comments(conn: sqlite3.Connection, task_id: str) -> list[kanban_db.Comment]:
    """The card's comments, those moved to the archive included. When the archive cannot give them, the live ones and a
    last line that says so: the drawer still opens, and does not look as if there were no more."""
    try:
        return kar.comments_with_archive(conn, task_id)
    except kar.ArchiveUnreadable as exc:
        live = kanban_db.list_comments(conn, task_id)
        return [*live, kanban_db.Comment(id=0, task_id=task_id, author="kanban", created_at=int(time.time()),
                                         body=f"Older comments of this card are not shown: {exc}")]


def board_tasks(
    conn: sqlite3.Connection, *, equals: dict[str, Optional[str]], include_archived: bool, q: str,
    home: Optional[str], viewer_home: frozenset[str], worker_created: set[str], done_limit: int,
    viewer_filter: Optional[tuple[str, list[str]]] = None,
) -> tuple[list[kanban_db.Task], int]:
    """``(cards in dispatch order, done cards matching in total)``: every matching open card plus the newest
    ``done_limit`` done ones, without their :data:`DETAIL_ONLY_FIELDS`. The filters run here because the client only
    holds part of the done column."""
    where, params = "1=1", []
    for col, val in equals.items():
        if val:
            where += f" AND {col} = ?"
            params.append(val)
    if home == "unstamped":
        # ``unhomed`` is the stored form of "no home session"; Task.from_row reads it as None.
        where += " AND TRIM(COALESCE(session_id, '')) IN ('', ?)"
        params.append(kanban_db.UNHOMED_SESSION)
    elif home == "this":
        clause, values = viewer_filter or kanban_db.home_filter(viewer_home)
        where += f" AND {clause}"
        params.extend(values)
    elif home == "worker":
        where += f" AND id IN ({_placeholders(list(worker_created))})"
        params.extend(worker_created)
    if q:
        match, needle = "{} LIKE ? ESCAPE '\\'", "%" + re.sub(r"([\\%_])", r"\\\1", q) + "%"
        if not q.isascii():  # LIKE folds ASCII case only; the Python call per row is slower, so only when needed
            conn.create_function("board_fold", 1, _fold, deterministic=True)
            match, needle = "instr(board_fold(CAST({} AS BLOB)), ?)", q.casefold()
        text = ("(id || ' ' || title || ' ' || COALESCE(body, '') || ' ' || COALESCE(result, '') || ' ' ||"
                " COALESCE(assignee, '') || ' ' || COALESCE(tenant, ''))")
        where += (f" AND ({match.format(text)}"
                  f" OR id IN (SELECT task_id FROM task_runs WHERE {match.format('summary')}))")
        params += [needle, needle]
    if not include_archived:
        where += " AND status != 'archived'"
    # SQLite picks the cards: handing every done row to Python costs more than the scan. A text search reads every
    # body, so its hits are kept for the three parts; without one, the total and the open cards (two ranges, where
    # ``!=`` would be a scan) come from the status index. The first row carries the done total.
    rows = conn.execute(
        f"WITH hit AS {'' if q else 'NOT '}MATERIALIZED (SELECT id, status, {_COMPLETED_KEY} AS finished FROM tasks WHERE {where}) "
        "SELECT NULL AS id, COUNT(*) AS n FROM hit WHERE status = 'done' "
        "UNION ALL SELECT id, 0 FROM hit WHERE (status < 'done' OR status > 'done') "
        "UNION ALL SELECT id, 0 FROM (SELECT id FROM hit WHERE status = 'done' "
        "ORDER BY finished DESC NULLS LAST, id DESC LIMIT ?)", [*params, done_limit]).fetchall()
    ids = [r["id"] for r in rows if r["id"] is not None]
    # Sort ids alone, then attach the rows: sorting whole rows spills bodies to temp files. The rows leave out
    # the text no board card draws.
    marks = _placeholders(ids)
    names = [c[0] for c in conn.execute("SELECT * FROM tasks LIMIT 0").description]
    columns = ", ".join(f"NULL AS {n}" if n in DETAIL_ONLY_FIELDS else f'"{n}"' for n in names)
    cards = {r["id"]: r for r in _dicts(conn.execute(f"SELECT {columns} FROM tasks WHERE id IN ({marks})", ids))}
    order = conn.execute(f"SELECT id FROM tasks WHERE id IN ({marks}) ORDER BY priority DESC, created_at ASC", ids)
    return [kanban_db.Task.from_row(cards[r["id"]]) for r in order.fetchall() if r["id"] in cards], sum(r["n"] for r in rows)


def _fold(raw: Optional[bytes]) -> Optional[str]:
    # Bytes, because SQLite fails the whole query on a cell that is not valid UTF-8.
    return None if raw is None else raw.decode("utf-8", "replace").casefold()


#: ``kanban_db._lossy_text`` for the cells of a large read: the same text without a Python call per cell.
fast_text = partial(str, encoding="utf-8", errors="replace")


def _dicts(cursor: sqlite3.Cursor) -> Iterator[dict]:
    """The rows as dicts. A ``sqlite3.Row`` finds a column by walking its names, and ``Task.from_row`` and the
    diagnostic rules look up tens of them per row: on a busy board that was a quarter of the board read."""
    names = [c[0] for c in cursor.description]
    return (dict(zip(names, row)) for row in cursor)


def _placeholders(ids: list) -> str:
    return ",".join(["?"] * len(ids))


def _compute_task_diagnostics(conn: sqlite3.Connection, task_ids: Optional[list[str]] = None) -> dict[str, list[dict]]:
    """``{task_id: [diagnostic_dict, ...]}`` (tasks with none omitted) via a few aggregate
    queries over the cards' tasks, events and runs."""
    from hermes_cli.config import load_config

    if task_ids is not None and not task_ids:
        return {}
    diag_config = kd.config_from_runtime_config(load_config())
    where, params = "status != 'archived'", []
    if task_ids is not None:
        where, params = f"id IN ({_placeholders(task_ids)})", task_ids
    rows = list(_dicts(conn.execute(f"SELECT {RULE_CARD_COLUMNS} FROM tasks WHERE {where}", params)))
    if not rows:
        return {}
    row_ids = [r["id"] for r in rows]

    def _rows_by_task(query: str, ids: list[str]) -> dict[str, list]:
        by_task: dict[str, list] = {tid: [] for tid in row_ids}
        for row in _dicts(conn.execute(query.format(cards=f"task_id IN ({_placeholders(ids)})"), ids)):
            by_task[row["task_id"]].append(row)
        return by_task

    # Liveness rules use tasks.last_heartbeat_at. The partial index (hence the redundant
    # ``!= 'heartbeat'``) skips the heartbeat log while preserving arrival order within each card's
    # history; ``+kind`` keeps SQLite off the kind index, which walks every card on the board.
    try:
        window = float(diag_config.get("block_cycle_window_seconds", 24 * 3600)) + 60  # the rules read the clock later
    except (TypeError, ValueError):
        window = 0.0  # the block-cycle rule cannot read it either and stays silent
    # One kind at a time: given a list of kinds, SQLite may walk every event on the board instead.
    triggered = {r["task_id"] for kind, since in [*((k, 0) for k in RULE_TRIGGER_KINDS), ("blocked", time.time() - window)]
                 for r in conn.execute("SELECT task_id FROM task_events WHERE kind = ? AND created_at >= ?", (kind, since))}
    # A blocked card's newest comment comes from its own query (the rule asks if one is newer than the block).
    kinds, opened = (",".join(f"'{k}'" for k in group) for group in (
        [k for k in kd.RULE_EVENT_KINDS if k != "commented"], RULE_PAYLOAD_KINDS))
    events_by_task = _rows_by_task(
        f"SELECT id, task_id, run_id, kind, created_at, CASE WHEN kind IN ({opened}) THEN payload END AS payload "
        f"FROM task_events WHERE {{cards}} AND kind != 'heartbeat' AND +kind IN ({kinds}) ORDER BY task_id, id",
        [r["id"] for r in rows if r["status"] in RULE_EVENT_STATUSES or r["id"] in triggered])
    blocked = [r["id"] for r in rows if r["status"] == "blocked"]
    for row in _dicts(conn.execute(
            "SELECT task_id, kind, MAX(created_at) AS created_at FROM task_events WHERE kind != 'heartbeat' "
            f"AND +kind = 'commented' AND task_id IN ({_placeholders(blocked)}) GROUP BY task_id", blocked)):
        events_by_task[row["task_id"]].append(row)
    runs_by_task = _rows_by_task(f"SELECT {RULE_RUN_COLUMNS} FROM task_runs WHERE {{cards}} ORDER BY id",
                                 [r["id"] for r in rows if r["status"] not in ("done", "archived", "running")])
    graph_by_task = kanban_db.task_graph_contexts(conn, [r["id"] for r in rows if r["status"] in ("blocked", "running")])
    out: dict[str, list[dict]] = {}
    for r in rows:
        tid = r["id"]
        if r["status"] == "done" and not events_by_task[tid]:
            continue  # every rule for a finished card starts from an event
        diags = kd.compute_task_diagnostics(
            r, events_by_task[tid], runs_by_task[tid], config=diag_config, graph=graph_by_task.get(tid))
        if diags:
            out[tid] = [d.to_dict() for d in diags]
    return out


def _warnings_summary_from_diagnostics(diagnostics: list[dict]) -> Optional[dict]:
    """Compact card badge summary ``{count, kinds, latest_at, highest_severity}``; None when empty."""
    if not diagnostics:
        return None
    kinds: dict[str, int] = {}
    count = latest = 0
    highest_idx, highest_sev = -1, None
    for d in diagnostics:
        n = d.get("count", 1)
        kinds[d["kind"]] = kinds.get(d["kind"], 0) + n
        count += n
        latest = max(latest, d.get("last_seen_at") or 0)
        sev = d.get("severity")
        if sev in kd.SEVERITY_ORDER and kd.SEVERITY_ORDER.index(sev) > highest_idx:
            highest_idx, highest_sev = kd.SEVERITY_ORDER.index(sev), sev
    return {"count": count, "kinds": kinds, "latest_at": latest, "highest_severity": highest_sev}
